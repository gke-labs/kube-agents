"""The credential broker's Prometheus surface.

A metrics-only listener serves the brokered tool invocations by tool,
subcommand and outcome; their wall-clock latency; the credentialed listener's
requests by route family and status code; the admission queue, as a histogram
of waits and a counter of refusals by the bound that held the request; and the
slots and child memory in use beside their caps. Two properties carry the
security argument and are what these tests hold: nothing a caller sends reaches
a label value, and the listener serves nothing but the exposition.

Run: python3 -m unittest test_credential_proxy_metrics -v
"""

import contextlib
import io
import json
import subprocess
import os
import re
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import yaml

import command_policy
import forge_budget
import credential_proxy
import task_confinement
import scoped_sa_pool
import vcs_readings
from credential_proxy import (
    CommandExecutor,
    CredentialProxyHandler,
    MetricsHandler,
    Policy,
    ProxyMetrics,
)

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

# The vocabulary every label value must come from: lower-case words and
# hyphens for tool, subcommand and status; a route prefix or `other` for the
# endpoint; three digits for the status code. A caller-supplied string that
# slipped into a label would fail all three.
_WORD_LABEL = re.compile(r"^[a-z0-9-]{1,32}$")
_ENDPOINT_LABEL = re.compile(r"^(/[a-z0-9/-]+|other)$")
_STATUS_CODE_LABEL = re.compile(r"^[0-9]{3}$")
_SERIES = re.compile(r"^(?P<name>[a-z_]+)(?:\{(?P<labels>[^}]*)\})? (?P<value>-?[0-9.]+(?:e[+-]?[0-9]+)?)$")
_LABEL_PAIR = re.compile(r'([a-z_]+)="((?:[^"\\]|\\.)*)"')
_STUB_FAILING_EXIT = 3
# The host serve() is handed for the metrics and health listeners: not the
# loopback address, so an assertion that the listener bound on it cannot be
# satisfied by a hard-coded loopback bind.
_PROBE_HOST = "10.96.0.9"
# The role shares `serve` installs on CredentialProxyHandler, whose class
# default is None (unbounded). A test that calls `serve` puts them back: a later
# class left with serve's bounded shares (session 2, scope 1 by default) gets
# 503 busy when its next request beats the previous release.
_SERVE_SHARES = (
    "session_slots", "profile_slots", "scope_slots", "lifecycle", "readings_sweep", "proposal_listings",
)


def _parse(exposition):
    """The exposition as {name: {frozenset(label pairs): value}}, checking its shape."""
    families = {}
    typed = set()
    for line in exposition.splitlines():
        if line.startswith("# TYPE "):
            typed.add(line.split()[2])
            continue
        if line.startswith("#"):
            continue
        match = _SERIES.match(line)
        assert match, f"not a Prometheus text line: {line!r}"
        labels = frozenset(_LABEL_PAIR.findall(match.group("labels") or ""))
        families.setdefault(match.group("name"), {})[labels] = float(match.group("value"))
    for name in families:
        base = re.sub(r"_(bucket|sum|count)$", "", name)
        assert base in typed, f"{name} has no # TYPE line"
    return families


# The class label the broker puts on the admission and duration series; every
# caller these tests drive is interactive.
INTERACTIVE = {credential_proxy.CLASS_LABEL: credential_proxy.CLASS_INTERACTIVE}


def _series(families, name, **labels):
    return families.get(name, {}).get(frozenset(labels.items()))


class _BrokerFixture(unittest.TestCase):
    """A real broker over TCP with a stub kubectl, and a fresh registry per test."""

    def setUp(self):
        for attribute in ("policy", "executor", "enforce_read_only", "max_request_bytes", "authenticator", "metrics"):
            self.addCleanup(
                self._restore,
                attribute,
                attribute in CredentialProxyHandler.__dict__,
                CredentialProxyHandler.__dict__.get(attribute),
            )
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        policy_path = Path(self.temp_dir.name) / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        CredentialProxyHandler.metrics = ProxyMetrics()
        CredentialProxyHandler.executor = CommandExecutor(
            timeout_seconds=5,
            max_output_bytes=4096,
            state_dir=str(Path(self.temp_dir.name) / "state"),
            scoped_pool=None,
            metrics=CredentialProxyHandler.metrics,
        )
        CredentialProxyHandler.metrics.set_admission_gauges(CredentialProxyHandler.executor.admission_snapshot)
        stub_dir = Path(self.temp_dir.name) / "bin"
        stub_dir.mkdir()
        stub = stub_dir / "kubectl"
        # `kubectl get failing` exits non-zero through an allowed verb, so the
        # command runs and fails rather than being refused before it starts.
        stub.write_text(
            "#!/bin/bash\n"
            f'case "$*" in *failing*) exit {_STUB_FAILING_EXIT} ;; esac\n'
            "echo pods\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        CredentialProxyHandler.executor.executables["kubectl"] = str(stub)
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = credential_proxy.NullAuthenticator()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    @staticmethod
    def _restore(attribute, present, value):
        if present:
            setattr(CredentialProxyHandler, attribute, value)
        else:
            with contextlib.suppress(AttributeError):
                delattr(CredentialProxyHandler, attribute)

    def post(self, argv, **extra):
        payload = {"requestId": "req-1", "argv": argv, **extra}
        request = urllib.request.Request(
            self.endpoint + "/v1/exec",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def get(self, path):
        try:
            with urllib.request.urlopen(self.endpoint + path) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    def families(self):
        return _parse(CredentialProxyHandler.metrics.render())


class ToolInvocationCountingTest(_BrokerFixture):
    def test_a_completed_command_counts_as_success_and_is_timed(self):
        status, body = self.post(["kubectl", "get", "pods"])
        self.assertEqual((200, "completed", 0), (status, body["status"], body["exitCode"]))
        families = self.families()
        self.assertEqual(
            1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="success")
        )
        self.assertEqual(1, _series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_tool_execution_duration_seconds_bucket", tool="kubectl", le="+Inf", **INTERACTIVE))

    def test_a_non_zero_exit_counts_as_error(self):
        # The response still says `completed`: it reports that the broker ran
        # the command, the counter reports how the command went.
        status, body = self.post(["kubectl", "get", "failing"])
        self.assertEqual((200, "completed", _STUB_FAILING_EXIT), (status, body["status"], body["exitCode"]))
        families = self.families()
        self.assertEqual(
            1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="error")
        )
        self.assertIsNone(
            _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="success")
        )

    def test_a_refused_command_counts_as_blocked_under_its_verb_and_is_not_timed(self):
        status, body = self.post(["kubectl", "delete", "pod", "x"])
        self.assertEqual((403, "blocked"), (status, body["status"]))
        families = self.families()
        self.assertEqual(
            1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="delete", status="blocked")
        )
        self.assertNotIn("kubeagents_tool_execution_duration_seconds_count", families)

    def test_an_unserved_executable_is_counted_as_other_and_never_named(self):
        status, body = self.post(["bash", "-c", "id"])
        self.assertEqual((403, "executable.allowlist"), (status, body["rule"]))
        exposition = CredentialProxyHandler.metrics.render()
        self.assertNotIn("bash", exposition)
        self.assertEqual(
            1, _series(_parse(exposition), "kubeagents_tool_invocations_total", tool="other", subcommand="other", status="blocked")
        )

    def test_caller_text_never_reaches_a_label(self):
        # A verb the vocabulary does not list, a namespace with a quote in it,
        # and a flag the policy does not know: each ends up under `other` and
        # none of the caller's own strings appears in the exposition.
        self.post(["kubectl", 'weirdverb"x', "pods"])
        self.post(["kubectl", "get", "pods", "--namespace", 'evil"ns'])
        self.post(["kubectl", "--nosuchflag", "value", "get", "pods"])
        exposition = CredentialProxyHandler.metrics.render()
        for text in ("weirdverb", "evil", "nosuchflag"):
            self.assertNotIn(text, exposition)
        families = _parse(exposition)
        for labels in families["kubeagents_tool_invocations_total"]:
            for key, value in labels:
                self.assertRegex(value, _WORD_LABEL, f"{key}={value!r} is not vocabulary")
        self.assertGreaterEqual(
            _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="other", status="blocked"),
            2,
            exposition,
        )

    def test_a_policy_rule_match_counts_as_blocked_under_its_verb(self):
        policy_path = Path(self.temp_dir.name) / "policy-with-rule.json"
        policy_path.write_text(
            json.dumps({"blockedMessage": "blocked", "rules": [
                {"id": "kubernetes.no-secrets", "pattern": r"\bkubectl\b.*\bsecrets?\b", "message": "no secrets"},
            ]}),
            encoding="utf-8",
        )
        CredentialProxyHandler.policy = Policy.load(str(policy_path))
        status, body = self.post(["kubectl", "get", "secrets"])
        self.assertEqual(403, status)
        self.assertIn("kubernetes.no-secrets", json.dumps(body))
        families = self.families()
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="blocked"))
        self.assertIsNone(_series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))

    def routed_git(self):
        # `/v1/exec` refuses `git` before either git gate, so admit it to count
        # what those gates refuse.
        routed = (*credential_proxy.EXEC_ROUTE_EXECUTABLES, "git")
        return mock.patch.object(credential_proxy, "EXEC_ROUTE_EXECUTABLES", routed)

    def test_git_counts_as_blocked_on_the_exec_route(self):
        status, body = self.post(["git", "status"])
        self.assertEqual(403, status)
        self.assertEqual("executable.allowlist", body.get("rule"))
        self.assertEqual(1, _series(self.families(), "kubeagents_tool_invocations_total", tool="git", subcommand="status", status="blocked"))

    def test_a_refused_git_argument_counts_as_blocked(self):
        with self.routed_git():
            status, body = self.post(["git", "-c", "x=y", "status"])
        self.assertEqual(403, status)
        self.assertEqual("git.argument.refused", body.get("rule"))
        self.assertEqual(1, _series(self.families(), "kubeagents_tool_invocations_total", tool="git", subcommand="status", status="blocked"))

    def test_a_git_write_outside_a_lease_counts_as_blocked(self):
        # No cwd, so the command would run at the shared workspace root, which
        # the lease floor refuses for a write.
        with self.routed_git():
            status, body = self.post(["git", "commit", "-m", "x"])
        self.assertEqual(403, status)
        self.assertEqual("git.workspace.lease", body.get("rule"))
        self.assertEqual(1, _series(self.families(), "kubeagents_tool_invocations_total", tool="git", subcommand="commit", status="blocked"))

    def test_a_cwd_outside_the_workspace_counts_as_error_and_is_not_timed(self):
        status, _ = self.post(["kubectl", "get", "pods"], cwd="/etc")
        self.assertEqual(400, status)
        families = self.families()
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="error"))
        self.assertIsNone(_series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="/v1/exec", status_code="400"))


class AbandonedCommandTest(unittest.TestCase):
    """A command the caller hung up on ran and was killed: counted and timed under
    its own outcome, since no response is written for log_request to count."""

    def test_an_abandoned_command_is_counted_and_timed(self):
        class _Abandoning:
            ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES

            def git_lease_violation(self, argv, cwd):
                return None

            def execute(self, argv, stdin=None, cwd=None, kubeconfig_context=None, wants_kubeconfig=False, caller=None):
                return credential_proxy.ExecutionResult(
                    exit_code=-9, stdout="", stderr="", duration_ms=1500, truncated=False, timed_out=False, abandoned=True,
                )

        previous = {name: CredentialProxyHandler.__dict__.get(name) for name in ("executor", "policy", "metrics", "max_request_bytes", "enforce_read_only", "authenticator")}
        for name, value in previous.items():
            self.addCleanup(setattr, CredentialProxyHandler, name, value)
        CredentialProxyHandler.executor = _Abandoning()
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.metrics = ProxyMetrics()
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = credential_proxy.NullAuthenticator()
        server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/v1/exec",
            data=json.dumps({"requestId": "req-a", "argv": ["kubectl", "get", "pods"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # The handler returns without writing, so the client sees the connection
        # close with no status line.
        with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
            urllib.request.urlopen(request, timeout=5)
        families = _parse(CredentialProxyHandler.metrics.render())
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="abandoned"))
        self.assertEqual(1, _series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))
        self.assertIsNone(_series(families, "kubeagents_credential_proxy_requests_total", endpoint="/v1/exec", status_code="200"))


class RequestCountingTest(_BrokerFixture):
    def test_requests_are_counted_by_route_family_and_status_code(self):
        self.post(["kubectl", "get", "pods"])
        self.post(["kubectl", "delete", "pod", "x"])
        self.assertEqual(200, self.get("/healthz"))
        self.assertEqual(404, self.get("/no/such/route"))
        families = self.families()
        counts = families["kubeagents_credential_proxy_requests_total"]
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="/v1/exec", status_code="200"))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="/v1/exec", status_code="403"))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="/healthz", status_code="200"))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="other", status_code="404"))
        for labels in counts:
            pairs = dict(labels)
            self.assertRegex(pairs["endpoint"], _ENDPOINT_LABEL)
            self.assertRegex(pairs["status_code"], _STATUS_CODE_LABEL)

    def test_the_path_itself_is_never_a_label(self):
        self.get("/v1/gcp/monitoring.googleapis.com/v3/projects/secret-project/timeSeries?filter=x")
        exposition = CredentialProxyHandler.metrics.render()
        self.assertNotIn("secret-project", exposition)
        self.assertNotIn("timeSeries", exposition)
        self.assertIn('endpoint="/v1/gcp"', exposition)


def _hold_a_slot(case, executor, seconds):
    """Hold a request slot for `seconds` on another thread; return once held.

    The returned thread's `held_at` is the monotonic time the slot was taken,
    the clock `queued_at` is on, so a test can bound a wait by when the slot
    could first come free (`held_at + seconds`) rather than by `seconds` alone.
    """
    held = threading.Event()

    def hold():
        with executor.request_slot():
            thread.held_at = time.monotonic()
            held.set()
            time.sleep(seconds)

    thread = threading.Thread(target=hold)
    thread.start()
    case.addCleanup(thread.join)
    case.assertTrue(held.wait(5), "the slot holder never got its slot")
    return thread


def _budgeted_executor(case, admits, metrics, max_output_bytes=1024):
    """An executor whose child memory budget admits exactly `admits` slot-taking requests."""
    per_request = (
        credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES
        + credential_proxy.OUTPUT_COPIES_PER_COMMAND * max_output_bytes
    )
    limit = (
        credential_proxy.BROKER_RESIDENT_RESERVE_BYTES
        + admits * per_request
    )
    floor = min(admits, credential_proxy.BUDGET_MINIMUM_ADMITTED_REQUESTS)
    with mock.patch.object(credential_proxy, "BUDGET_MINIMUM_ADMITTED_REQUESTS", floor):
        executor = CommandExecutor(
            timeout_seconds=5,
            max_output_bytes=max_output_bytes,
            state_dir=case.temp_dir.name,
            scoped_pool=None,
            max_concurrent_commands=8,
            memory_limit_bytes=limit,
            metrics=metrics,
        )
    case.assertEqual(admits, executor.requests_the_budget_admits())
    return executor


class AdmissionMetricsTest(unittest.TestCase):
    """The queue the child memory budget created, made visible: a histogram of
    admission waits by the bound that held the request, a counter of refusals
    by bound, and gauges of what is in use against each cap. Observed on the
    executor, rendered by the registry serve() hands it."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.metrics = ProxyMetrics()

    def executor(self, **kwargs):
        executor = CommandExecutor(
            timeout_seconds=5,
            max_output_bytes=1024,
            state_dir=self.temp_dir.name,
            scoped_pool=None,
            metrics=self.metrics,
            **kwargs,
        )
        self.metrics.set_admission_gauges(executor.admission_snapshot)
        return executor

    def families(self):
        return _parse(self.metrics.render())

    def test_every_admission_is_observed_even_a_short_one(self):
        # The log line starts at COMMAND_SLOT_WAIT_LOG_MS; the histogram does
        # not, so an idle broker's p50 is a measured zero, not an absence. An
        # admission that never waited blames neither bound: `none`.
        executor = self.executor()
        with executor.request_slot():
            pass
        families = self.families()
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="none", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_bucket", bound="none", le="0.1", **INTERACTIVE))
        self.assertIsNone(_series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="slot", **INTERACTIVE))

    def test_an_unwaited_admission_is_none_whether_the_budget_is_on_or_off(self):
        # The label an idle broker shows does not flip with the memory limit:
        # at the 2Gi default most admissions wait for nothing, and `budget`
        # there would blame a budget that held nothing.
        for executor in (self.executor(), _budgeted_executor(self, admits=4, metrics=self.metrics)):
            with executor.request_slot():
                pass
        families = self.families()
        self.assertEqual(2, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="none", **INTERACTIVE))
        self.assertIsNone(_series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="budget", **INTERACTIVE))
        self.assertIsNone(_series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="slot", **INTERACTIVE))

    def test_a_wait_for_a_slot_is_observed_under_the_slot_bound(self):
        executor = self.executor(max_concurrent_commands=1)
        _hold_a_slot(self, executor, seconds=1)
        queued_at = time.monotonic()
        with executor.request_slot():
            waited = time.monotonic() - queued_at
        families = self.families()
        # Two admissions: the holder's, which waited for nothing and is `none`,
        # and this one, under the slot cap.
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="none", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="slot", **INTERACTIVE))
        self.assertIsNone(_series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="budget", **INTERACTIVE))
        total = _series(families, "kubeagents_credential_proxy_admission_wait_seconds_sum", bound="slot", **INTERACTIVE)
        self.assertGreaterEqual(total, 0.5)
        self.assertLessEqual(total, waited + 0.1)
        # Cumulative buckets in bound order: this wait is past the first edge
        # and inside the last; the holder's zero sits in `none`'s first bucket.
        buckets = [
            _series(families, "kubeagents_credential_proxy_admission_wait_seconds_bucket", bound="slot", le=str(bound), **INTERACTIVE)
            for bound in credential_proxy.ADMISSION_WAIT_BUCKETS
        ]
        self.assertEqual(buckets, sorted(buckets))
        self.assertEqual(0, buckets[0])
        self.assertEqual(1, buckets[-1])
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_bucket", bound="none", le="0.1", **INTERACTIVE))

    def test_a_wait_for_the_budget_is_observed_under_the_budget_bound(self):
        # Eight slots, a budget for one: the second request waits for the
        # first's reservation, which is the queue #2632 measured.
        executor = _budgeted_executor(self, admits=1, metrics=self.metrics)
        self.metrics.set_admission_gauges(executor.admission_snapshot)
        _hold_a_slot(self, executor, seconds=1)
        with executor.request_slot():
            pass
        families = self.families()
        # The holder's admission waited for nothing (`none`); this one waited
        # under the budget: with the budget on and no slot ever full, the
        # budget is what the queue is for.
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="none", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="budget", **INTERACTIVE))
        self.assertIsNone(_series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="slot", **INTERACTIVE))
        self.assertGreaterEqual(_series(families, "kubeagents_credential_proxy_admission_wait_seconds_sum", bound="budget", **INTERACTIVE), 0.5)

    def test_the_buckets_put_the_preflight_cap_and_the_refusal_bound_on_an_edge(self):
        # 15 s is the cap the Cluster Agent preflight puts on one brokered
        # call; 60 s is COMMAND_SLOT_WAIT_SECONDS, past which the
        # broker refuses. A dashboard reads "how often did a wait cross
        # either" off a bucket ratio only if both are bucket bounds.
        self.assertIn(15.0, credential_proxy.ADMISSION_WAIT_BUCKETS)
        self.assertIn(float(credential_proxy.COMMAND_SLOT_WAIT_SECONDS), credential_proxy.ADMISSION_WAIT_BUCKETS)
        self.assertEqual(list(credential_proxy.ADMISSION_WAIT_BUCKETS), sorted(credential_proxy.ADMISSION_WAIT_BUCKETS))

    def test_a_refusal_at_the_slot_cap_carries_its_bound(self):
        executor = self.executor(max_concurrent_commands=1)
        _hold_a_slot(self, executor, seconds=1)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                with executor.request_slot():
                    self.fail("a slot was granted while the holder still had it")
        self.assertEqual(credential_proxy.ADMISSION_BOUND_SLOT, raised.exception.bound)

    def test_a_refusal_by_the_budget_carries_its_bound(self):
        executor = _budgeted_executor(self, admits=1, metrics=self.metrics)
        _hold_a_slot(self, executor, seconds=1)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                with executor.request_slot():
                    self.fail("admitted past the budget")
        self.assertEqual(credential_proxy.ADMISSION_BOUND_BUDGET, raised.exception.bound)

    def test_with_the_budget_off_a_refusal_behind_the_queue_head_is_the_slot_cap(self):
        # The request fits and no slot is full at the instant of refusal, so
        # the queue ahead is what held it. With the budget off that queue can
        # only be waiting for a slot; `budget` here would send the operator to
        # raise a limit the broker is not using. The text agrees.
        executor = self.executor(max_concurrent_commands=2, memory_limit_bytes=None)
        with executor._slot_condition:
            executor._slots_in_use = 1
            bound = executor._held_bound(takes_slot=True, saw_slots_full=False)
            self.assertEqual(credential_proxy.ADMISSION_BOUND_SLOT, bound)
            self.assertIn("waiting on its limit of 2 concurrent commands", executor._refusal_text(True, bound))
            executor._slots_in_use = 0

    def test_with_the_budget_on_a_refusal_behind_the_queue_head_is_the_budget(self):
        executor = _budgeted_executor(self, admits=2, metrics=self.metrics)
        with executor._slot_condition:
            executor._slots_in_use = 1
            executor._reserved_bytes = credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES
            bound = executor._held_bound(takes_slot=True, saw_slots_full=False)
            self.assertEqual(credential_proxy.ADMISSION_BOUND_BUDGET, bound)
            self.assertIn("waiting for its child memory budget", executor._refusal_text(True, bound))
            executor._slots_in_use = 0
            executor._reserved_bytes = 0

    def test_a_refusal_in_the_wake_of_a_freed_slot_counts_under_the_cap_it_waited_behind_and_says_so(self):
        # Budget admitting more than the slot cap, so the cap is the binding
        # bound. At the instant of refusal a slot has just freed (the waiter
        # woke on that notify) and the request fits, yet it spent its wait
        # behind the cap: the counter and the 503 text must both say so, as
        # the histogram would.
        executor = _budgeted_executor(self, admits=4, metrics=self.metrics)
        executor.max_concurrent_commands = 2
        with executor._slot_condition:
            executor._slots_in_use = 1
            executor._reserved_bytes = credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES
            bound = executor._held_bound(takes_slot=True, saw_slots_full=True)
            self.assertEqual(credential_proxy.ADMISSION_BOUND_SLOT, bound)
            self.assertIn("concurrent commands", executor._refusal_text(True, bound))
            self.assertNotIn("memory budget", executor._refusal_text(True, bound))
            self.assertEqual(credential_proxy.ADMISSION_BOUND_BUDGET, executor._held_bound(takes_slot=True, saw_slots_full=False))
            executor._slots_in_use = 0
            executor._reserved_bytes = 0

    def test_a_budget_sized_to_the_slot_cap_counts_a_convoy_refusal_under_the_cap_like_its_waits(self):
        # Both bounds bind at once: two slots, a budget for exactly two, both
        # held. The ninth-of-eight shape on an install whose limit admits the
        # cap exactly. The waits in that convoy are observed under `slot`
        # (the cap was full); a refusal must count the same way, not under
        # `budget` because the budget also happens to be full at the instant.
        executor = _budgeted_executor(self, admits=2, metrics=self.metrics)
        executor.max_concurrent_commands = 2
        with executor._slot_condition:
            executor._slots_in_use = 2
            executor._reserved_bytes = 2 * credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES
            self.assertFalse(executor._fits_budget(True), "the budget is full too")
            bound = executor._held_bound(takes_slot=True, saw_slots_full=True)
            self.assertEqual(credential_proxy.ADMISSION_BOUND_SLOT, bound)
            self.assertIn("without reaching a free slot", executor._refusal_text(True, bound))
            executor._slots_in_use = 0
            executor._reserved_bytes = 0

    def test_a_slot_less_reserver_is_held_by_the_budget_whatever_the_cap_did(self):
        executor = _budgeted_executor(self, admits=2, metrics=self.metrics)
        self.assertEqual(credential_proxy.ADMISSION_BOUND_BUDGET, executor._held_bound(takes_slot=False, saw_slots_full=True))

    def test_a_reservation_that_yielded_is_observed_once_from_its_first_arrival(self):
        # A route refresher that steps aside for a vcs verb leaves `_admit` by
        # AdmissionYielded, which carries its arrival, and re-enters with a
        # deadline on the same thread handing the arrival back: one
        # admission, observed once, from the first leg's arrival.
        executor = _budgeted_executor(self, admits=1, metrics=self.metrics)
        holder = _hold_a_slot(self, executor, 0.4)  # the one admission the budget has
        with self.assertRaises(credential_proxy.AdmissionYielded) as raised:
            with executor.reserve_child_memory(yield_when=lambda: True):
                self.fail("admitted instead of yielding")
        arrival = raised.exception.queued_at
        # Only the holder's own (unwaited, `none`) admission is observed so far.
        self.assertIsNone(_series(_parse(self.metrics.render()), "kubeagents_credential_proxy_admission_wait_seconds_count", bound="budget", **INTERACTIVE))
        holder.join()
        with executor.reserve_child_memory(deadline=time.monotonic() + 5, queued_at=arrival):
            pass
        families = _parse(self.metrics.render())
        # The second leg was admitted at once, but it carries the first leg's
        # arrival, so it is a waited admission under the budget, not `none`.
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="budget", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_wait_seconds_count", bound="none", **INTERACTIVE))
        # Measured from the first leg's arrival, which comes after the holder
        # took its slot, so the wait is at least the time from arrival to the
        # earliest the slot could come free -- not the whole 0.4 s hold, which
        # it misses by however long after the hold began the first leg arrived
        # (#3127). The 1e-6 is the rendered sum's six-decimal rounding.
        # No guard on the gap itself: a gap of 0.4 s or more means the first
        # leg was admitted rather than yielded, which self.fail above catches,
        # and any shorter gap leaves a floor the regression (a wait near zero)
        # falls under.
        earliest_release = holder.held_at + 0.4
        self.assertGreaterEqual(
            _series(families, "kubeagents_credential_proxy_admission_wait_seconds_sum", bound="budget", **INTERACTIVE),
            earliest_release - arrival - 1e-6,
        )

    def test_the_snapshot_is_typed_and_the_render_reads_its_fields(self):
        snapshot = self.executor(max_concurrent_commands=3).admission_snapshot()
        self.assertIsInstance(snapshot, credential_proxy.AdmissionSnapshot)
        self.assertEqual((0, 3, 0, None), tuple(snapshot))

    def test_a_refusal_at_the_refresh_lock_carries_its_bound(self):
        executor = self.executor()
        self.assertTrue(executor._refresh_lock.acquire(blocking=False))
        self.addCleanup(executor._refresh_lock.release)
        with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
            executor._acquire_refresh_lock("github", time.monotonic() + 0.1, None)
        self.assertEqual(credential_proxy.ADMISSION_BOUND_REFRESH_LOCK, raised.exception.bound)

    def test_a_refusal_by_the_session_limit_carries_its_bound(self):
        slots = credential_proxy.SessionSlots(1)
        with slots.acquire(credential_proxy.CALLER_ROLE_SESSION):
            with self.assertRaises(credential_proxy.CommandSlotUnavailable) as raised:
                with slots.acquire(credential_proxy.CALLER_ROLE_SESSION):
                    self.fail("a second session command was admitted past the limit")
        self.assertEqual(credential_proxy.ADMISSION_BOUND_SESSION, raised.exception.bound)

    def test_refusals_are_counted_by_bound_and_nothing_else(self):
        self.metrics.record_refusal(credential_proxy.ADMISSION_BOUND_SLOT)
        self.metrics.record_refusal(credential_proxy.ADMISSION_BOUND_SLOT)
        self.metrics.record_refusal(credential_proxy.ADMISSION_BOUND_BUDGET)
        families = self.families()
        self.assertEqual(2, _series(families, "kubeagents_credential_proxy_admission_refusals_total", bound="slot", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_refusals_total", bound="budget", **INTERACTIVE))
        for labels in families["kubeagents_credential_proxy_admission_refusals_total"]:
            self.assertEqual({"bound", "class"}, {key for key, _ in labels})
            self.assertRegex(dict(labels)["bound"], _WORD_LABEL)
            self.assertIn(dict(labels)["class"], credential_proxy.CLASSES)

    def test_a_refusal_bound_outside_the_vocabulary_is_counted_as_other(self):
        # The label set is closed: a bound the code does not name counts under
        # `other` rather than opening a series per message.
        self.metrics.record_refusal("something a caller wrote")
        families = self.families()
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_refusals_total", bound="other", **INTERACTIVE))
        self.assertNotIn("something a caller wrote", self.metrics.render())

    def test_the_gauges_read_the_slots_and_bytes_in_use_against_each_cap(self):
        executor = _budgeted_executor(self, admits=2, metrics=self.metrics)
        self.metrics.set_admission_gauges(executor.admission_snapshot)
        idle = self.families()
        self.assertEqual(0, _series(idle, "kubeagents_credential_proxy_slots_in_use"))
        self.assertEqual(0, _series(idle, "kubeagents_credential_proxy_child_memory_reserved_bytes"))
        self.assertEqual(8, _series(idle, "kubeagents_credential_proxy_slot_cap"))
        self.assertEqual(executor.children_budget_bytes, _series(idle, "kubeagents_credential_proxy_child_memory_budget_bytes"))
        _hold_a_slot(self, executor, seconds=1)
        busy = self.families()
        self.assertEqual(1, _series(busy, "kubeagents_credential_proxy_slots_in_use"))
        self.assertEqual(
            credential_proxy.REQUEST_CHILD_MEMORY_RESERVE_BYTES,
            _series(busy, "kubeagents_credential_proxy_child_memory_reserved_bytes"),
        )

    def test_with_the_budget_off_the_budget_gauge_is_absent_and_the_cap_stands(self):
        # No limit at all, or one under the floor: the budget is off and the
        # series is absent, which is the signal #2463 describes, not a zero
        # that reads as "nothing reserved".
        self.executor(memory_limit_bytes=None)
        families = self.families()
        self.assertNotIn("kubeagents_credential_proxy_child_memory_budget_bytes", families)
        self.assertEqual(credential_proxy.DEFAULT_MAX_CONCURRENT_COMMANDS, _series(families, "kubeagents_credential_proxy_slot_cap"))

    def test_a_registry_without_an_executor_renders_no_gauges(self):
        families = self.families()
        for name in (
            "kubeagents_credential_proxy_slots_in_use",
            "kubeagents_credential_proxy_child_memory_reserved_bytes",
            "kubeagents_credential_proxy_slot_cap",
            "kubeagents_credential_proxy_child_memory_budget_bytes",
        ):
            self.assertNotIn(name, families)


class BusyRouteCountingTest(_BrokerFixture):
    def test_a_busy_exec_answer_counts_a_refusal_under_its_bound(self):
        # The one site per route that answers the busy 503 counts the refusal
        # from the exception's bound, so the counter never parses a message.
        executor = CredentialProxyHandler.executor
        executor.max_concurrent_commands = 1
        _hold_a_slot(self, executor, seconds=2)
        with mock.patch.object(credential_proxy, "COMMAND_SLOT_WAIT_SECONDS", 0.2):
            status, body = self.post(["kubectl", "get", "pods"])
        self.assertEqual((503, "busy", "CREDENTIAL_PROXY_BUSY"), (status, body["status"], body["code"]))
        families = self.families()
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_admission_refusals_total", bound="slot", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="busy"))


class BrokerFailureLabelsTest(unittest.TestCase):
    """The failures family carries kind and tool: a timeout per tool it ran,
    every other kind under the fixed word, so a query by kind alone sums the
    tools and a query by tool finds which CLI is timing out."""

    FAMILY = "kubeagents_broker_execution_failures_total"

    def test_timeouts_render_per_tool_and_other_kinds_under_none(self):
        metrics = ProxyMetrics()
        metrics.record_failure("exec_timeout", tool="kubectl")
        metrics.record_failure("exec_timeout", tool="kubectl")
        metrics.record_failure("exec_timeout", tool="gcloud")
        metrics.record_failure("vcs_failed")
        families = _parse(metrics.render())
        self.assertEqual(2, _series(families, self.FAMILY, kind="exec_timeout", tool="kubectl"))
        self.assertEqual(1, _series(families, self.FAMILY, kind="exec_timeout", tool="gcloud"))
        self.assertEqual(1, _series(families, self.FAMILY, kind="vcs_failed", tool="none"))
        self.assertEqual(3, len(families[self.FAMILY]))
        self.assertIn("tool", metrics.render().split(f"# HELP {self.FAMILY}", 1)[1].split("\n", 1)[0])

    def test_a_tool_outside_the_closed_set_is_folded_to_other(self):
        metrics = ProxyMetrics()
        metrics.record_failure("exec_timeout", tool="curl")
        families = _parse(metrics.render())
        self.assertEqual(1, _series(families, self.FAMILY, kind="exec_timeout", tool="other"))


class ForgeBudgetSeriesTest(unittest.TestCase):
    """The forge-call budget's series: calls sent by priority and provider,
    calls held by priority, and the quota a provider last reported."""

    CALLS = "kubeagents_vcs_forge_calls_total"
    HELD = "kubeagents_vcs_forge_calls_held_total"
    LIMIT = "kubeagents_vcs_forge_quota_limit"
    REMAINING = "kubeagents_vcs_forge_quota_remaining"
    LAG = "kubeagents_vcs_forge_job_lag_seconds"
    LISTING_AGE = "kubeagents_vcs_forge_proposal_listing_oldest_age_seconds"
    LISTING_NONE = "kubeagents_vcs_forge_proposal_listing_counted_none"
    LISTING_UNKNOWN = "kubeagents_vcs_forge_proposal_listing_unknown_answers_total"

    def test_no_budget_renders_no_series(self):
        families = _parse(ProxyMetrics().render())
        for family in (self.CALLS, self.HELD, self.LIMIT, self.REMAINING):
            self.assertNotIn(family, families)

    def test_calls_holds_and_the_least_remaining_quota_are_rendered(self):
        metrics = ProxyMetrics()
        budget = metrics.forge_budget = forge_budget.ForgeBudget(clock=lambda: 1_800_000_000.0)
        acme = forge_budget.QuotaKey("github.com", "acme")
        for _ in range(3):
            budget.admit(acme, "github")
        budget.admit(forge_budget.QuotaKey("gogs.example.com"), "gogs")
        budget.observe(acme, "github", types.SimpleNamespace(limit=5000, remaining=400, reset_at=1_800_000_600.0))
        budget.observe(
            forge_budget.QuotaKey("github.com", "other"), "github",
            types.SimpleNamespace(limit=12500, remaining=9000, reset_at=1_800_000_600.0),
        )
        with budget.named("readings-sweep"), self.assertRaises(Exception):
            budget.admit(acme, "github")
        families = _parse(metrics.render())
        self.assertEqual(3, _series(families, self.CALLS, priority="1", provider="github"))
        self.assertEqual(1, _series(families, self.CALLS, priority="1", provider="other"))
        self.assertEqual(1, _series(families, self.HELD, priority="4"))
        self.assertEqual(0, _series(families, self.HELD, priority="2"))
        self.assertEqual(3, len(families[self.HELD]))
        self.assertEqual(5000, _series(families, self.LIMIT, provider="github", resource="core"))
        self.assertEqual(400, _series(families, self.REMAINING, provider="github", resource="core"))
        self.assertEqual(1, len(families[self.REMAINING]))

    def test_the_proposal_listing_s_lag_and_oldest_age_are_rendered(self):
        metrics = ProxyMetrics()
        self.assertNotIn(self.LAG, _parse(metrics.render()))
        listing = metrics.proposal_listings = types.SimpleNamespace(
            lag=lambda: 0.0, oldest_age=lambda: None, counted_none=lambda: {"not_found": 2},
            unknown_answers=lambda: {"too_old": 7, "never_listed": 1},
        )
        families = _parse(metrics.render())
        self.assertEqual(0, _series(families, self.LAG, job="proposal-listing"))
        # Absent until a repository is listed.
        self.assertEqual({}, families.get(self.LISTING_AGE, {}))
        listing.lag, listing.oldest_age = (lambda: 75.5), (lambda: 640.25)
        families = _parse(metrics.render())
        self.assertEqual(75.5, _series(families, self.LAG, job="proposal-listing"))
        self.assertEqual(640.25, _series(families, self.LISTING_AGE))
        self.assertEqual(2, _series(families, self.LISTING_NONE, reason="not_found"))
        self.assertEqual(0, _series(families, self.LISTING_NONE, reason="failed_refreshes"))
        self.assertEqual(2, len(families[self.LISTING_NONE]))
        # One series for each reason a repository is answered unknown, 0 included.
        self.assertEqual(7, _series(families, self.LISTING_UNKNOWN, reason="too_old"))
        self.assertEqual(1, _series(families, self.LISTING_UNKNOWN, reason="never_listed"))
        self.assertEqual(0, _series(families, self.LISTING_UNKNOWN, reason="too_many_open"))
        self.assertEqual(len(credential_proxy.proposal_listing.UNKNOWN_REASONS), len(families[self.LISTING_UNKNOWN]))
        self.assertIn(f"# TYPE {self.LISTING_UNKNOWN} counter", metrics.render())

    def test_each_quota_a_provider_counts_apart_is_its_own_series(self):
        metrics = ProxyMetrics()
        budget = metrics.forge_budget = forge_budget.ForgeBudget(clock=lambda: 1_800_000_000.0)
        for resource, limit, remaining in (("core", 5000, 4812), ("search", 30, 0), ("graphql", 5000, 4990)):
            budget.observe(
                forge_budget.QuotaKey("github.com", "acme", resource), "github",
                types.SimpleNamespace(limit=limit, remaining=remaining, reset_at=1_800_000_600.0),
            )
        # A second owner's search quota with more left: the least remaining is the one shown.
        budget.observe(
            forge_budget.QuotaKey("github.com", "other", "search"), "github",
            types.SimpleNamespace(limit=30, remaining=29, reset_at=1_800_000_600.0),
        )
        families = _parse(metrics.render())
        self.assertEqual(4812, _series(families, self.REMAINING, provider="github", resource="core"))
        self.assertEqual(0, _series(families, self.REMAINING, provider="github", resource="search"))
        self.assertEqual(30, _series(families, self.LIMIT, provider="github", resource="search"))
        self.assertEqual(4990, _series(families, self.REMAINING, provider="github", resource="graphql"))
        self.assertEqual(3, len(families[self.REMAINING]))
        self.assertEqual(3, len(families[self.LIMIT]))

    def test_a_quota_name_no_shipped_provider_declares_is_labelled_other(self):
        metrics = ProxyMetrics()
        budget = metrics.forge_budget = forge_budget.ForgeBudget(clock=lambda: 1_800_000_000.0)
        for name, remaining in (("made-up-1", 7), ("made-up-2", 5)):
            budget.observe(
                forge_budget.QuotaKey("github.com", "acme", name), "github",
                types.SimpleNamespace(limit=10, remaining=remaining, reset_at=1_800_000_600.0),
            )
        families = _parse(metrics.render())
        self.assertEqual(5, _series(families, self.REMAINING, provider="github", resource="other"))
        self.assertEqual(1, len(families[self.REMAINING]))


class ForgePaceSeriesTest(unittest.TestCase):
    """The pace series: a forge that reports no quota, the figure it is paced
    at, what its repositories need, and the two warnings."""

    WATCHED = "kubeagents_vcs_forge_pace_watched_seconds"
    CALLS = "kubeagents_vcs_forge_pace_calls_per_hour"
    REPOSITORIES = "kubeagents_vcs_forge_pace_repositories"
    NEEDED = "kubeagents_vcs_forge_pace_needed_calls_per_hour"
    REFUSALS = "kubeagents_vcs_forge_pace_refusals"
    WARNING = "kubeagents_vcs_forge_pace_warning"
    PER_PROVIDER = (CALLS, REPOSITORIES, NEEDED, REFUSALS, WARNING)

    def setUp(self):
        self.now = 1_800_000_000.0
        self.metrics = ProxyMetrics()
        self.budget = self.metrics.forge_budget = forge_budget.ForgeBudget(
            clock=lambda: self.now, monotonic=lambda: self.now, calls_configured=True, calls_per_window=5000
        )
        self.budget.repositories = lambda: {
            ("gitlab.example.com", ""): 2000,
            ("gitlab.other.example", ""): 3000,
            ("gitea.example.com", ""): 2000,
            ("gogs.example.com", ""): 7,
        }

    def held_runs(self, host: str, provider: str, count: int = 3) -> None:
        key = forge_budget.QuotaKey(host)
        for _ in range(count):
            with self.budget.named("issue-poll"):
                for _ in range(10_000):
                    try:
                        self.budget.admit(key, provider)
                    except Exception:
                        break
                    self.budget.answered(key, provider)
            self.now += forge_budget.PACE_SLOT_SECONDS

    def families(self):
        return _parse(self.metrics.render())

    def test_no_budget_renders_no_series(self):
        families = _parse(ProxyMetrics().render())
        for family in (self.WATCHED, *self.PER_PROVIDER):
            self.assertNotIn(family, families)

    def test_a_forge_that_reports_its_quota_has_the_watched_gauge_alone(self):
        key = forge_budget.QuotaKey("github.com", "acme")
        self.budget.admit(key, "github")
        self.budget.observe(key, "github", types.SimpleNamespace(limit=5000, remaining=4000, reset_at=self.now + 600))
        self.budget.answered(key, "github")
        self.now += 90
        families = self.families()
        self.assertEqual(90, _series(families, self.WATCHED))
        for family in self.PER_PROVIDER:
            self.assertNotIn(family, families)

    def test_a_forge_behind_its_figure_is_rendered_with_the_figure_it_needs(self):
        # Gitea counts its limit over the hour, where a figure is named; GitLab's minute names none.
        self.held_runs("gitea.example.com", "gitea")
        families = self.families()
        self.assertEqual(5000, _series(families, self.CALLS, provider="gitea", source="configured"))
        self.assertEqual(2000, _series(families, self.REPOSITORIES, provider="gitea"))
        # Two requests a listing on Gitea: 12 an hour a repository for the issue poll, not 6.
        self.assertEqual(26666, _series(families, self.NEEDED, provider="gitea"))
        self.assertEqual(0, _series(families, self.REFUSALS, provider="gitea"))
        self.assertEqual(1, _series(families, self.WARNING, provider="gitea", warning="behind"))
        self.assertEqual(0, _series(families, self.WARNING, provider="gitea", warning="refused"))
        for family in self.PER_PROVIDER[:4]:
            self.assertEqual(1, len(families[family]), family)

    def test_a_refusing_forge_is_rendered_with_its_refusals(self):
        key = forge_budget.QuotaKey("gitlab.example.com")
        for _ in range(4):
            self.budget.admit(key, "gitlab")
            self.budget.refused(key, "gitlab")
            self.now += 60
        families = self.families()
        self.assertEqual(4, _series(families, self.REFUSALS, provider="gitlab"))
        self.assertEqual(1, _series(families, self.WARNING, provider="gitlab", warning="refused"))
        self.assertEqual(0, _series(families, self.WARNING, provider="gitlab", warning="behind"))

    def test_of_two_hosts_of_a_provider_the_one_with_a_warning_is_rendered_and_another_provider_beside_it(self):
        quiet = forge_budget.QuotaKey("gitlab.other.example")
        with self.budget.named("issue-poll"):
            self.budget.admit(quiet, "gitlab")
        self.budget.answered(quiet, "gitlab")
        self.held_runs("gitlab.example.com", "gitlab")
        # A provider the image does not ship is folded into `other`.
        gogs = forge_budget.QuotaKey("gogs.example.com")
        self.budget.admit(gogs, "gogs")
        self.budget.answered(gogs, "gogs")
        families = self.families()
        # The quiet host needs more (3,000 repositories) and has no warning: the one behind is shown.
        self.assertEqual(2000, _series(families, self.REPOSITORIES, provider="gitlab"))
        self.assertEqual(1, _series(families, self.WARNING, provider="gitlab", warning="behind"))
        self.assertEqual(7, _series(families, self.REPOSITORIES, provider="other"))
        self.assertEqual(0, _series(families, self.WARNING, provider="other", warning="behind"))
        # No job with a known cost asked on it, so no figure is needed.
        self.assertIsNone(_series(families, self.NEEDED, provider="other"))
        self.assertEqual(2, len(families[self.CALLS]))

    def test_of_two_warned_hosts_of_a_provider_the_refusing_one_is_rendered(self):
        # In host order the one behind comes first; the one that refuses is not hidden by it.
        self.held_runs("a.gitlab.example", "gitlab")
        refusing = forge_budget.QuotaKey("b.gitlab.example")
        for _ in range(3):
            self.budget.admit(refusing, "gitlab")
            self.budget.refused(refusing, "gitlab")
            self.now += 60
        families = self.families()
        self.assertEqual(1, _series(families, self.WARNING, provider="gitlab", warning="refused"))
        self.assertEqual(0, _series(families, self.WARNING, provider="gitlab", warning="behind"))
        self.assertEqual(3, _series(families, self.REFUSALS, provider="gitlab"))

    def test_the_default_figure_says_so(self):
        budget = self.metrics.forge_budget = forge_budget.ForgeBudget(clock=lambda: self.now, monotonic=lambda: self.now)
        key = forge_budget.QuotaKey("gitlab.example.com")
        budget.admit(key, "gitlab")
        budget.answered(key, "gitlab")
        families = self.families()
        self.assertEqual(1000, _series(families, self.CALLS, provider="gitlab", source="default"))
        # Nobody counts the repositories for this budget.
        self.assertNotIn(self.REPOSITORIES, families)


class ForgePaceRepositoriesTest(unittest.TestCase):
    """The managed repositories counted by the host and scope the budget keeps a quota under."""

    def setUp(self):
        self.addCleanup(setattr, credential_proxy, "_pace_repository_cache", None)
        credential_proxy._pace_repository_cache = None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token = Path(tmp.name) / "token"
        token.write_text("tok\n", encoding="utf-8")
        self.registry = credential_proxy.providers.Registry(
            {
                "forges": [
                    {"provider": provider, "host": host, "token_path": str(token), "allowed_paths": ()}
                    for provider, host in (("gitlab", "gitlab.example.com"), ("gitea", "gitea.example.com"))
                ]
            }
        )

    def count(self, keys):
        with mock.patch.object(credential_proxy, "sweep_repositories", return_value=frozenset(keys)):
            return credential_proxy.forge_pace_repositories(self.registry)

    def test_each_repository_counts_under_its_forges_host(self):
        counts = self.count(
            {
                "gitlab:gitlab.example.com/platform/infra",
                "gitlab:gitlab.example.com/platform/apps/web",
                "gitea:gitea.example.com/ops/tools",
                # Registered for one provider on a host another serves, and a host nobody serves: not counted.
                "gitea:gitlab.example.com/ops/tools",
                "gitlab:gitlab.elsewhere.example/a/b",
            }
        )
        self.assertEqual({("gitlab.example.com", ""): 2, ("gitea.example.com", ""): 1}, counts)
        key = forge_budget.quota_key(self.registry.resolve("gitlab.example.com/platform/infra")[0], "platform/infra")
        self.assertIn((key.host, key.scope), counts)

    def test_where_the_quota_is_per_owner_each_repository_counts_under_its_owner(self):
        scope = next(cls for cls in credential_proxy.providers.AVAILABLE if cls.name == "github").quota_scope
        github = types.SimpleNamespace(name="github", hosts=("github.example.com",), quota_scope=scope)
        registry = types.SimpleNamespace(resolve=lambda locator: (github, locator.split("/", 1)[1]))
        keys = {"github:github.example.com/Acme/infra", "github:github.example.com/acme/apps", "github:github.example.com/other/tools"}
        with mock.patch.object(credential_proxy, "sweep_repositories", return_value=frozenset(keys)):
            counts = credential_proxy.forge_pace_repositories(registry)
        self.assertEqual({("github.example.com", "acme"): 2, ("github.example.com", "other"): 1}, counts)

    def test_the_count_is_kept_for_the_lists_cache_time(self):
        host = ("gitlab.example.com", "")
        self.assertEqual({host: 1}, self.count({"gitlab:gitlab.example.com/a/b"}))
        self.assertEqual({host: 1}, self.count({"gitlab:gitlab.example.com/a/b", "gitlab:gitlab.example.com/a/c"}))
        credential_proxy._pace_repository_cache = None
        self.assertEqual({host: 2}, self.count({"gitlab:gitlab.example.com/a/b", "gitlab:gitlab.example.com/a/c"}))

    def test_an_unreadable_list_raises_and_the_budget_reports_no_count(self):
        budget = forge_budget.ForgeBudget()
        key = forge_budget.QuotaKey("gitlab.example.com")
        budget.admit(key, "gitlab")
        budget.answered(key, "gitlab")
        with mock.patch.object(credential_proxy, "sweep_repositories", side_effect=OSError("unreadable")):
            budget.repositories = lambda: credential_proxy.forge_pace_repositories(self.registry)
            with self.assertLogs(forge_budget.LOGGER, "WARNING"):
                self.assertIsNone(budget.pace()[0].repositories)


class TaskConfinementLabelsTest(unittest.TestCase):
    """kubeagents_task_confinement_total's closed label sets (#11217): a word
    outside them folds, so no value opens a series of its own. The broker's
    counting is tested end to end in test_credential_proxy_profile."""

    FAMILY = credential_proxy.TASK_CONFINEMENT_METRIC

    def test_each_outcome_and_flag_is_its_own_series(self):
        metrics = ProxyMetrics()
        metrics.record_confinement("gcloud", "container", "refused", "--location")
        metrics.record_confinement("gcloud", "container", "refused", "--location")
        metrics.record_confinement("gcloud", "container", "admitted", "none")
        families = _parse(metrics.render())
        self.assertEqual(
            2, _series(families, self.FAMILY, tool="gcloud", subcommand="container", outcome="refused", flag="--location")
        )
        self.assertEqual(
            1, _series(families, self.FAMILY, tool="gcloud", subcommand="container", outcome="admitted", flag="none")
        )
        self.assertEqual(2, len(families[self.FAMILY]))

    def test_an_unknown_flag_counts_as_other(self):
        metrics = ProxyMetrics()
        metrics.record_confinement("gcloud", "container", "refused", "--some-new-flag")
        metrics.record_confinement("gcloud", "container", "refused", "us-east1")
        families = _parse(metrics.render())
        self.assertEqual(
            2, _series(families, self.FAMILY, tool="gcloud", subcommand="container", outcome="refused", flag="other")
        )
        self.assertNotIn("--some-new-flag", metrics.render())
        self.assertNotIn("us-east1", metrics.render())

    def test_an_unknown_outcome_counts_as_a_refusal(self):
        metrics = ProxyMetrics()
        metrics.record_confinement("kubectl", "get", None, "none")
        metrics.record_confinement("kubectl", "get", "weird", "none")
        families = _parse(metrics.render())
        self.assertEqual(2, _series(families, self.FAMILY, tool="kubectl", subcommand="get", outcome="refused", flag="none"))
        self.assertNotIn("weird", metrics.render())

    def test_every_confinement_flag_is_a_flag(self):
        # The flag label's vocabulary is task_confinement's constant set.
        self.assertTrue(task_confinement.CONFINEMENT_FLAGS)
        for flag in task_confinement.CONFINEMENT_FLAGS:
            self.assertRegex(flag, r"^--?[a-z][a-z-]*$")


class VcsProviderLabelsTest(unittest.TestCase):
    """The version-control family carries a provider beside verb and status:
    the built forge a request resolved to, `none` on every exit before one
    did (the ungated capabilities verb included, for every caller but a
    profile), so a query by provider
    finds which forge is failing and a query by verb and status alone sums
    the forges."""

    FAMILY = "kubeagents_vcs_requests_total"

    def test_two_providers_under_one_verb_and_status_are_two_series(self):
        metrics = ProxyMetrics()
        metrics.record_vcs("proposal-create", "success", "github")
        metrics.record_vcs("proposal-create", "success", "github")
        metrics.record_vcs("proposal-create", "success", "gitlab")
        metrics.record_vcs("proposal-list", "blocked")
        families = _parse(metrics.render())
        self.assertEqual(2, _series(families, self.FAMILY, verb="proposal-create", status="success", provider="github"))
        self.assertEqual(1, _series(families, self.FAMILY, verb="proposal-create", status="success", provider="gitlab"))
        self.assertEqual(1, _series(families, self.FAMILY, verb="proposal-list", status="blocked", provider="none"))
        self.assertEqual(3, len(families[self.FAMILY]))
        self.assertIn("provider", metrics.render().split(f"# HELP {self.FAMILY}", 1)[1].split("\n", 1)[0])

    def test_a_provider_outside_the_known_set_is_folded_to_other(self):
        metrics = ProxyMetrics()
        metrics.record_vcs("proposal-create", "success", "gogs")
        families = _parse(metrics.render())
        self.assertEqual(1, _series(families, self.FAMILY, verb="proposal-create", status="success", provider="other"))
        self.assertNotIn("gogs", metrics.render())

    def test_a_status_outside_the_closed_set_is_folded_to_error(self):
        # An exit that named no outcome (a bare return) or an unlisted word
        # lands under error rather than breaking the whole exposition.
        metrics = ProxyMetrics()
        metrics.record_vcs("proposal-create", None, "github")
        metrics.record_vcs("proposal-create", "weird", "github")
        metrics.record_vcs("proposal-create", "success", "github")
        families = _parse(metrics.render())
        self.assertEqual(2, _series(families, self.FAMILY, verb="proposal-create", status="error", provider="github"))
        self.assertEqual(1, _series(families, self.FAMILY, verb="proposal-create", status="success", provider="github"))
        self.assertNotIn("None", metrics.render())
        self.assertNotIn("weird", metrics.render())


class BrokerFailureCountingTest(_BrokerFixture):
    """The broker's own failures count by kind: a timeout, a broker fault on
    the exec route, a git failure on the version-control route; a refusal, a
    busy and a missing route count nothing here."""

    FAMILY = "kubeagents_broker_execution_failures_total"

    def assert_failure_count(self, kind, expected=1, tool="none"):
        # Recorded as the response is written, so poll briefly, as the vcs
        # test does, before reading the value. Only a timeout names a tool;
        # every other kind carries the fixed word.
        deadline = time.monotonic() + 2.0
        while True:
            count = _series(self.families(), self.FAMILY, kind=kind, tool=tool)
            if count == expected or time.monotonic() > deadline:
                break
            time.sleep(0.02)
        self.assertEqual(expected, count)

    def test_a_timed_out_command_counts_as_exec_timeout_beside_its_error(self):
        slow = Path(self.temp_dir.name) / "bin" / "slow-kubectl"
        slow.write_text("#!/bin/bash\nsleep 3\n", encoding="utf-8")
        slow.chmod(0o755)
        CredentialProxyHandler.executor.executables["kubectl"] = str(slow)
        CredentialProxyHandler.executor.timeout_seconds = 1
        status, body = self.post(["kubectl", "get", "pods"])
        self.assertEqual((200, "completed", 124, True), (status, body["status"], body["exitCode"], body["timedOut"]))
        self.assert_failure_count("exec_timeout", tool="kubectl")
        self.assertIsNone(_series(self.families(), self.FAMILY, kind="exec_timeout", tool="none"))
        self.assertEqual(
            1, _series(self.families(), "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="error")
        )

    def test_a_broker_fault_on_the_exec_route_counts_as_exec_failed(self):
        with mock.patch.object(CredentialProxyHandler.executor, "execute", side_effect=RuntimeError("boom")):
            status, _ = self.post(["kubectl", "get", "pods"])
        self.assertEqual(500, status)
        self.assert_failure_count("exec_failed")
        self.assertIsNone(_series(self.families(), self.FAMILY, kind="exec_timeout", tool="kubectl"))

    def test_a_git_failure_on_the_vcs_route_counts_as_vcs_failed(self):
        def failing(payload):
            raise subprocess.CalledProcessError(128, ["git", "push"], stderr="fatal: remote error")
        with VcsRequestCountingTest.vcs_route(self, "proposal-create", failing):
            status, body = VcsRequestCountingTest.post_vcs(self, "proposal-create", {"repository": "github:example.com/o/r"})
        self.assertEqual((502, "GIT_FAILED"), (status, body["code"]))
        self.assert_failure_count("vcs_failed")

    def test_a_refusal_a_busy_and_a_missing_route_count_no_failure(self):
        self.assertEqual(403, self.post(["kubectl", "delete", "pod", "x"])[0])
        self.assertEqual(404, self.get("/v1/vcs/no-such-verb"))
        with mock.patch.object(
            CredentialProxyHandler.executor, "execute",
            side_effect=credential_proxy.CommandSlotUnavailable("full"),
        ):
            self.assertEqual(503, self.post(["kubectl", "get", "pods"])[0])
        exposition = CredentialProxyHandler.metrics.render()
        self.assertIn(f"# TYPE {self.FAMILY} counter", exposition, "the family renders with no series on a broker that has not failed")
        self.assertEqual({}, _parse(exposition).get(self.FAMILY, {}))

    def test_the_kind_follows_the_route_family_and_the_status(self):
        """The decision as a table over real paths, through the same label
        derivation the request counter uses: the broker's own routes count
        500, 502 and 504 and not their busy 503; the relays, whose upstream
        status passes through, count the whole 5xx class; the legacy
        /v1/github refresh name is the forge mint; the chat relays count
        nothing, since their 502 is the caller's channel or scope; an unlisted
        family is other_failed; nothing outside 5xx counts anywhere."""
        kind = credential_proxy._broker_failure_kind
        label = credential_proxy._endpoint_label
        cases = [
            ("/v1/exec", "500", "exec_failed"),
            ("/v1/exec", "503", None),
            ("/v1/exec", "403", None),
            ("/v1/vcs/proposal-create", "502", "vcs_failed"),
            ("/v1/vcs/proposal-create", "500", "vcs_failed"),
            ("/v1/vcs/proposal-create", "503", None),
            (credential_proxy.AUTOMERGE_SWITCH_PATH, "502", "vcs_failed"),
            (credential_proxy.AUTOMERGE_SWITCH_PATH, "503", None),
            ("/v1/forge/github/token", "502", "forge_refresh_failed"),
            ("/v1/forge/github/token", "503", None),
            ("/v1/github/refresh", "502", "forge_refresh_failed"),
            (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "504", "api_relay_failed"),
            (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "503", "api_relay_failed"),
            (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "500", "api_relay_failed"),
            (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "501", "api_relay_failed"),
            (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "507", "api_relay_failed"),
            (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "499", None),
            (credential_proxy.API_RELAY_PREFIX + "container/v1/projects/p", "600", None),
            (credential_proxy.mcp_policy.MCP_RELAY_PREFIX + "x", "502", "api_relay_failed"),
            (credential_proxy.watcher_policy.WATCHER_K8S_PREFIX + "c/api/v1/events", "502", "api_relay_failed"),
            (credential_proxy.watcher_policy.WATCHER_GCP_PREFIX + "x", "503", "api_relay_failed"),
            ("/v1/chat/post", "502", None),
            ("/v1/chat/api/x", "500", None),
            ("/v1/chat/a2a/events", "502", None),
            ("/v1/chat/teams/events", "502", None),
            ("/v1/chat/teams/socket", "502", None),
            ("/v1/chat/teams/socket", "500", None),
            ("/v1/feedback/report", "502", "other_failed"),
            ("/no/such/route", "500", "other_failed"),
            ("/no/such/route", "404", None),
        ]
        for path, status, want in cases:
            with self.subTest(path=path, status=status):
                self.assertEqual(want, kind(label(path), status))

    def test_an_unreadable_managed_list_counts_as_vcs_failed_despite_its_503(self):
        forge = mock.Mock()
        forge.name = "github"
        broker = mock.Mock()
        broker.registry.resolve.return_value = (forge, "example.com/o/r")
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", broker, create=True),
            mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={"proposal-list": lambda payload: {"items": []}}),
            mock.patch.object(credential_proxy, "repository_is_managed", side_effect=OSError("mount gone")),
        ):
            status, body = VcsRequestCountingTest.post_vcs(self, "proposal-list", {"repository": "o/r"})
        self.assertEqual((503, "MANAGED_REPOSITORIES_UNAVAILABLE"), (status, body["code"]))
        self.assert_failure_count("vcs_failed")

    def test_an_unreadable_managed_list_on_a_forge_refresh_counts_as_forge_refresh_failed(self):
        handler = CredentialProxyHandler.__new__(CredentialProxyHandler)
        handler.path = "/v1/forge/refresh"
        handler.metrics = CredentialProxyHandler.metrics
        handler.executor = None
        handler._json = lambda status, payload: None
        with mock.patch.object(credential_proxy, "repository_is_managed", side_effect=OSError("mount gone")):
            self.assertFalse(handler._repository_is_permitted("o/r", "github"))
        families = self.families()
        self.assertEqual(1, _series(families, self.FAMILY, kind="forge_refresh_failed", tool="none"))
        self.assertIsNone(_series(families, self.FAMILY, kind="vcs_failed", tool="none"))

    def test_an_unsupported_method_on_a_relay_path_counts_nothing(self):
        request = urllib.request.Request(self.endpoint + credential_proxy.API_RELAY_PREFIX + "x", method="PUT")
        try:
            with urllib.request.urlopen(request) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
        self.assertEqual(501, status)
        time.sleep(0.1)
        self.assertEqual({}, self.families().get(self.FAMILY, {}))

    def test_a_failed_chat_event_pull_counts_as_chat_pull_failed(self):
        relay = mock.Mock()
        relay.pull.side_effect = RuntimeError("subscription gone")
        with mock.patch.object(CredentialProxyHandler, "chat_relay", relay, create=True):
            self.assertEqual(503, self.get("/v1/chat/events"))
        self.assert_failure_count("chat_pull_failed")

    def test_the_kinds_are_a_closed_vocabulary_the_operator_can_pin(self):
        self.assertEqual(
            frozenset({"exec_timeout", "exec_failed", "vcs_failed", "forge_refresh_failed", "api_relay_failed", "chat_pull_failed", "other_failed"}),
            credential_proxy.BROKER_FAILURE_KINDS,
        )
        self.assertEqual(
            frozenset({"success", "error", "blocked", "busy", "abandoned"}),
            credential_proxy.TOOL_STATUSES,
        )


class VcsRequestCountingTest(_BrokerFixture):
    """The version-control route counts by verb, outcome and provider, the way the exec route counts tools."""

    def post_vcs(self, verb, payload=None):
        request = urllib.request.Request(
            self.endpoint + "/v1/vcs/" + verb,
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def assert_vcs_count(self, verb, status, expected=1, msg=None, provider="none"):
        """Assert the series reaches `expected`, polling first: the outcome is
        recorded after the response is written, so a scrape right behind the
        answer can precede the increment, and a series that already exists from
        an earlier request reads one short. At the deadline the assertion fails
        with the last value seen, so a miscount still names the real number.
        `provider` is `none` unless the request resolved a forge: the routes
        `vcs_route` builds are ungated, so nothing resolves one."""
        deadline = time.monotonic() + 2.0
        while True:
            count = _series(self.families(), "kubeagents_vcs_requests_total", verb=verb, status=status, provider=provider)
            if count == expected or time.monotonic() > deadline:
                break
            time.sleep(0.02)
        self.assertEqual(expected, count, msg)

    @contextlib.contextmanager
    def vcs_route(self, verb, fn):
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", object(), create=True),
            mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={verb: fn}),
            mock.patch.object(credential_proxy.vcs_broker, "UNGATED_VERBS", frozenset({verb})),
        ):
            yield

    @contextlib.contextmanager
    def gated_route(self, verb, fn, forge_name="github"):
        """A gated route behind a registry that resolves every repository to
        one forge named `forge_name`, with the managed list answering yes."""
        forge = mock.Mock()
        forge.name = forge_name
        broker = mock.Mock()
        broker.registry.resolve.return_value = (forge, "example.com/o/r")
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", broker, create=True),
            mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={verb: fn}),
            mock.patch.object(credential_proxy, "repository_is_managed", return_value=True),
        ):
            yield

    def test_a_proposal_through_a_resolved_forge_carries_its_provider(self):
        with self.gated_route("proposal-create", lambda payload: {"number": 7}):
            status, _ = self.post_vcs("proposal-create", {"repository": "github:example.com/o/r"})
        self.assertEqual(200, status)
        self.assert_vcs_count("proposal-create", "success", provider="github")
        self.assertIsNone(_series(self.families(), "kubeagents_vcs_requests_total", verb="proposal-create", status="success", provider="none"))

    def test_the_job_header_names_the_job_of_the_routes_forge_calls_and_a_hold_is_answered_with_its_time(self):
        budget = forge_budget.ForgeBudget()
        seen = []

        def route(payload):
            seen.append(budget.current_job())
            if budget.current_job():
                raise forge_budget.held(1_800_000_600.0)
            return {"number": 7}

        def post(headers):
            request = urllib.request.Request(
                self.endpoint + "/v1/vcs/proposal-list",
                data=json.dumps({"repository": "github:example.com/o/r"}).encode("utf-8"),
                headers={"Content-Type": "application/json", **headers},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read())

        with self.gated_route("proposal-list", route):
            CredentialProxyHandler.vcs.forge_budget = budget
            self.assertEqual(200, post({})[0])
            status, answer = post({forge_budget.JOB_HEADER: "Issue-Poll"})
            self.assertEqual(429, status)
            self.assertEqual("FORGE_RATE_LIMITED", answer["code"])
            self.assertEqual(1_800_000_600, answer["retry_at"])
            self.assertEqual("broker", answer["held_by"])
            # A name off the list is counted as the last priority's, never refused for it.
            self.assertEqual(429, post({forge_budget.JOB_HEADER: "made-up"})[0])
        self.assertEqual(["", "issue-poll", "other"], seen)
        self.assertEqual("", budget.current_job())

    def test_a_request_refused_before_a_forge_resolved_carries_provider_none(self):
        # A body that is not an object is refused before the resolve; a host no
        # forge serves is refused by the resolve itself. Neither names a forge.
        with self.gated_route("proposal-create", lambda payload: {"number": 7}):
            status, _ = self.post_vcs("proposal-create", ["not", "an", "object"])
        self.assertEqual(400, status)
        self.assert_vcs_count("proposal-create", "error", provider="none")
        broker = mock.Mock()
        broker.registry.resolve.side_effect = credential_proxy.providers.ForgeUnsupported("bitbucket.example is not a forge this install serves")
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", broker, create=True),
            mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={"proposal-create": lambda payload: {"number": 7}}),
        ):
            status, _ = self.post_vcs("proposal-create", {"repository": "bitbucket.example/o/r"})
        self.assertEqual(501, status)
        self.assert_vcs_count("proposal-create", "blocked", provider="none")
        for labels in self.families()["kubeagents_vcs_requests_total"]:
            self.assertEqual("none", dict(labels)["provider"])

    def test_a_proposal_the_forge_accepted_counts_as_success_under_its_verb(self):
        with self.vcs_route("proposal-create", lambda payload: {"number": 7}):
            status, _ = self.post_vcs("proposal-create", {"repository": "github:example.com/o/r"})
        self.assertEqual(200, status)
        self.assert_vcs_count("proposal-create", "success")

    def test_an_underscored_verb_counts_under_the_hyphenated_name(self):
        with self.vcs_route("proposal-create", lambda payload: {"number": 7}):
            self.post_vcs("proposal_create")
        self.assert_vcs_count("proposal-create", "success")

    def test_an_unknown_verb_counts_as_other_and_blocked_and_is_never_named(self):
        with self.vcs_route("proposal-create", lambda payload: {"number": 7}):
            status, _ = self.post_vcs("secret-verb-from-caller")
        self.assertEqual(404, status)
        self.assert_vcs_count("other", "blocked")
        self.assertNotIn("secret-verb", CredentialProxyHandler.metrics.render())

    def test_a_forge_fault_counts_as_error(self):
        def failing(payload):
            raise RuntimeError("forge said no")

        with self.vcs_route("proposal-create", failing):
            status, _ = self.post_vcs("proposal-create")
        self.assertEqual(500, status)
        self.assert_vcs_count("proposal-create", "error")

    def test_an_unmanaged_repository_counts_as_blocked(self):
        def refused(payload):
            raise PermissionError("not managed")

        with self.vcs_route("proposal-create", refused):
            status, _ = self.post_vcs("proposal-create")
        self.assertEqual(403, status)
        self.assert_vcs_count("proposal-create", "blocked")

    def test_a_broker_at_its_cap_counts_as_busy(self):
        @contextlib.contextmanager
        def no_slot_free(caller=None, klass=None):
            raise credential_proxy.CommandSlotUnavailable("limit of 8 concurrent commands")
            yield  # pragma: no cover

        with (
            self.vcs_route("proposal-list", lambda payload: {"items": []}),
            mock.patch.object(CredentialProxyHandler.executor, "request_slot", no_slot_free),
        ):
            status, _ = self.post_vcs("proposal-list")
        self.assertEqual(503, status)
        self.assert_vcs_count("proposal-list", "busy")

    def test_a_repository_field_that_cannot_be_read_counts_as_error_and_an_unserved_host_as_blocked(self):
        # The exceptions `registry.resolve` raises: an unreadable field, an
        # allowlist refusal (GitLab's 403), and a host no forge serves, which is
        # `ForgeUnsupported` and fixes its own 501.
        cases = (
            (credential_proxy.providers.WorkspaceError("bad repository", status=400), 400, "error"),
            (credential_proxy.providers.WorkspaceError("not allowed", status=403), 403, "blocked"),
            (credential_proxy.providers.ForgeUnsupported("bitbucket.example is not a forge this install serves"), 501, "blocked"),
        )
        counted = {}
        for exc, status, want in cases:
            broker = mock.Mock()
            broker.registry.resolve.side_effect = exc
            with (
                mock.patch.object(CredentialProxyHandler, "vcs", broker, create=True),
                mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={"proposal-list": lambda payload: {"items": []}}),
            ):
                got, _ = self.post_vcs("proposal-list", {"repository": "nonsense"})
            self.assertEqual(status, got)
            counted[want] = counted.get(want, 0) + 1
            self.assert_vcs_count("proposal-list", want, counted[want], (status, want))

    def test_a_caller_that_leaves_the_queue_counts_as_abandoned(self):
        @contextlib.contextmanager
        def caller_gone(caller=None, klass=None):
            raise credential_proxy.CallerHungUp()
            yield  # pragma: no cover

        with (
            self.vcs_route("proposal-list", lambda payload: {"items": []}),
            mock.patch.object(CredentialProxyHandler.executor, "request_slot", caller_gone),
        ):
            # Nothing is written back, so the client sees the connection close.
            with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
                self.post_vcs("proposal-list")
        self.assert_vcs_count("proposal-list", "abandoned")

    def test_an_unreadable_managed_list_counts_as_error_not_blocked(self):
        forge = mock.Mock()
        forge.name = "github"
        broker = mock.Mock()
        broker.registry.resolve.return_value = (forge, "example.com/o/r")
        with (
            mock.patch.object(CredentialProxyHandler, "vcs", broker, create=True),
            mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={"proposal-list": lambda payload: {"items": []}}),
            mock.patch.object(credential_proxy, "repository_is_managed", side_effect=OSError("mount gone")),
        ):
            status, body = self.post_vcs("proposal-list", {"repository": "o/r"})
        self.assertEqual(503, status)
        self.assertEqual("MANAGED_REPOSITORIES_UNAVAILABLE", body["code"])
        # The forge resolved before the list was read, so the fault names it.
        self.assert_vcs_count("proposal-list", "error", provider="github")
        self.assertIsNone(_series(self.families(), "kubeagents_vcs_requests_total", verb="proposal-list", status="blocked", provider="github"))

    def test_every_label_value_is_from_the_closed_vocabularies(self):
        with self.vcs_route("proposal-create", lambda payload: {"number": 7}):
            self.post_vcs("proposal-create")
        with self.vcs_route("proposal-create", lambda payload: {"number": 7}):
            self.post_vcs("nope")
        self.assert_vcs_count("other", "blocked")
        for labels in self.families()["kubeagents_vcs_requests_total"]:
            pairs = dict(labels)
            self.assertIn(pairs["verb"], credential_proxy.vcs_broker.VCS_VERBS | {credential_proxy.LABEL_OTHER})
            self.assertIn(pairs["status"], credential_proxy.VCS_STATUSES)
            self.assertIn(pairs["provider"], credential_proxy.VCS_PROVIDERS | {credential_proxy.VCS_PROVIDER_NONE, credential_proxy.LABEL_OTHER})

    @contextlib.contextmanager
    def real_registry_route(self, forges, verb, fn, managed):
        """A gated route behind the real `providers.Registry` built from
        `forges` (each given a token file), with the managed list answering
        `managed`: the resolve is the registry's own, stubs and all."""
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "token"
            token.write_text("tok\n", encoding="utf-8")
            # GitHub scopes by App installation and refuses allowed_paths.
            entries = [
                {**entry, "token_path": str(token), **({} if entry["provider"] == "github" else {"allowed_paths": ()})}
                for entry in forges
            ]
            broker = mock.Mock()
            broker.registry = credential_proxy.providers.Registry({"forges": entries})
            with (
                mock.patch.object(CredentialProxyHandler, "vcs", broker, create=True),
                mock.patch.object(credential_proxy.vcs_broker, "route_table", return_value={verb: fn}),
                mock.patch.object(credential_proxy, "repository_is_managed", return_value=managed),
            ):
                yield

    def test_every_shipped_forge_records_its_own_name(self):
        # Behavioural rather than a read of the constant: each forge class the
        # image ships, configured on a host of its own, resolves a repository
        # there and the series carries that class's name unfolded.
        for cls in credential_proxy.providers.AVAILABLE:
            with self.subTest(provider=cls.name):
                host = cls.default_hosts[0] if cls.default_hosts else f"{cls.name}.example.com"
                repo_path = "acme/proj/_git/infra" if cls.name == "azure-devops" else "acme/infra"
                with self.real_registry_route([{"provider": cls.name, "host": host}], "proposal-view", lambda payload: {"proposal": {}}, True):
                    status, _ = self.post_vcs("proposal-view", {"repository": f"https://{host}/{repo_path}", "number": 1})
                self.assertEqual(200, status)
                self.assert_vcs_count("proposal-view", "success", provider=cls.name)

    def test_a_host_the_registry_only_stubs_records_no_provider(self):
        # A github-only install: gitlab.com and bitbucket.org resolve to the
        # registry's placeholder forges, which name a gap, not a forge this
        # install has. The series must not call them one.
        with self.real_registry_route([{"provider": "github", "host": "github.com"}], "proposal-view", lambda payload: {"proposal": {}}, False):
            for repository in ("https://gitlab.com/acme/infra", "https://bitbucket.org/acme/infra"):
                status, _ = self.post_vcs("proposal-view", {"repository": repository, "number": 1})
                self.assertEqual(403, status, repository)
            status, _ = self.post_vcs("proposal-view", {"repository": "https://github.com/acme/infra", "number": 1})
            self.assertEqual(403, status)
        self.assert_vcs_count("proposal-view", "blocked", 2, provider="none")
        self.assert_vcs_count("proposal-view", "blocked", 1, provider="github")
        self.assertEqual(2, len(self.families()["kubeagents_vcs_requests_total"]))

    def test_a_tls_refusal_from_git_counts_as_error_and_leaves_the_exposition_readable(self):
        def untrusted(payload):
            raise subprocess.CalledProcessError(
                128, ["git", "fetch"],
                stderr="fatal: unable to access 'https://github.com/o/r/': SSL certificate problem: certificate signer not trusted\n",
            )

        with self.gated_route("proposal-create", untrusted):
            status, body = self.post_vcs("proposal-create", {"repository": "github:example.com/o/r"})
        # Answered 502 by name, the same status as any other git failure on
        # this route: the forge's certificate did not verify, which is a fault
        # of the upstream, not a refusal at the route.
        self.assertEqual((502, "FORGE_TLS_UNTRUSTED"), (status, body["code"]))
        self.assert_vcs_count("proposal-create", "error", provider="github")
        self.assertIn("# TYPE kubeagents_vcs_requests_total counter", CredentialProxyHandler.metrics.render())

    def test_the_verb_vocabulary_is_the_route_table(self):
        self.assertEqual(set(credential_proxy.vcs_broker.route_table(mock.Mock())), set(credential_proxy.vcs_broker.VCS_VERBS))


class ForgeHealthMetricTest(unittest.TestCase):
    """The sweep's forge health, as the broker renders it."""

    CONNECTED = "kubeagents_vcs_forge_connected"
    REPOSITORIES = "kubeagents_vcs_forge_repositories"
    AGE = "kubeagents_vcs_forge_checked_age_seconds"

    def forge(self, provider="github", checked_at=None, **states):
        repositories = tuple((state, states[state]) for state in vcs_readings.CONNECTION_STATES if states.get(state))
        return vcs_readings.ForgeHealth(provider, repositories, time.time() if checked_at is None else checked_at)

    def samples(self, text, family):
        return [line for line in text.splitlines() if line.startswith(family + "{")]

    def test_no_family_before_the_first_sweep_or_with_no_forge(self):
        metrics = ProxyMetrics()
        self.assertNotIn("kubeagents_vcs_forge_", metrics.render())
        metrics.set_forge_health(())
        self.assertNotIn("kubeagents_vcs_forge_", metrics.render())

    def test_a_connected_provider_renders_one_and_every_state_from_zero(self):
        metrics = ProxyMetrics()
        metrics.set_forge_health([self.forge(ok=3)])
        text = metrics.render()
        self.assertIn(f"# TYPE {self.CONNECTED} gauge", text)
        self.assertIn(f"# TYPE {self.REPOSITORIES} gauge", text)
        self.assertIn(f"# TYPE {self.AGE} gauge", text)
        self.assertEqual([f'{self.CONNECTED}{{provider="github"}} 1'], self.samples(text, self.CONNECTED))
        states = {
            line.split('state="')[1].split('"')[0]: line.rsplit(" ", 1)[1]
            for line in self.samples(text, self.REPOSITORIES)
        }
        self.assertEqual(set(vcs_readings.CONNECTION_STATES), set(states))
        self.assertEqual("3", states.pop("ok"))
        self.assertEqual({"0"}, set(states.values()))

    def test_a_provider_with_a_failing_repository_renders_zero_and_the_count(self):
        metrics = ProxyMetrics()
        metrics.set_forge_health([self.forge(provider="gitlab", ok=2, unauthorized=1)])
        text = metrics.render()
        self.assertIn(f'{self.CONNECTED}{{provider="gitlab"}} 0', text)
        self.assertIn(f'{self.REPOSITORIES}{{provider="gitlab",state="unauthorized"}} 1', text)
        self.assertIn(f'{self.REPOSITORIES}{{provider="gitlab",state="ok"}} 2', text)

    def test_the_only_labels_are_the_provider_and_the_state(self):
        """Closed vocabularies only: nothing a managed key or a configuration spells reaches a label."""
        metrics = ProxyMetrics()
        metrics.set_forge_health([self.forge(ok=1), self.forge(provider="gitlab", unreachable=2)])
        text = metrics.render()
        names = set()
        for family in (self.CONNECTED, self.REPOSITORIES, self.AGE):
            for line in self.samples(text, family):
                names.update(re.findall(r'([a-z_]+)="', line))
        self.assertEqual({"provider", "state"}, names)

    def test_a_new_report_replaces_the_last(self):
        metrics = ProxyMetrics()
        metrics.set_forge_health([self.forge(unreachable=1)])
        metrics.set_forge_health([self.forge(provider="gitlab", ok=1)])
        text = metrics.render()
        self.assertEqual([f'{self.CONNECTED}{{provider="gitlab"}} 1'], self.samples(text, self.CONNECTED))
        metrics.set_forge_health(())
        self.assertNotIn("kubeagents_vcs_forge_", metrics.render())

    def test_providers_this_image_does_not_ship_are_one_other_series(self):
        metrics = ProxyMetrics()
        metrics.set_forge_health([
            self.forge(provider="not-a-forge", other=1, checked_at=1000.0),
            self.forge(provider='bad"provider', other=2, checked_at=time.time()),
            self.forge(provider="other", ok=1, checked_at=2000.0),
        ])
        text = metrics.render()
        self.assertEqual([f'{self.CONNECTED}{{provider="other"}} 0'], self.samples(text, self.CONNECTED))
        self.assertIn(f'{self.REPOSITORIES}{{provider="other",state="other"}} 3', text)
        self.assertIn(f'{self.REPOSITORIES}{{provider="other",state="ok"}} 1', text)
        self.assertEqual(1, len(self.samples(text, self.AGE)), "the newest check of the merged providers")
        self.assertNotIn("not-a-forge", text)
        self.assertNotIn("bad", text)

    def test_every_sample_line_is_distinct(self):
        metrics = ProxyMetrics()
        metrics.set_forge_health([self.forge(provider=name, other=1) for name in ("a", "b", "c")] + [self.forge(ok=1)])
        lines = [line for line in metrics.render().splitlines() if line.startswith("kubeagents_vcs_forge_")]
        keys = [line.rsplit(" ", 1)[0] for line in lines]
        self.assertEqual(len(keys), len(set(keys)))

    def test_the_age_moves_with_the_clock_and_an_old_attempt_keeps_its_value_series_while_the_sweep_reports(self):
        """A repository whose credential cannot name itself is not attempted
        again. Its provider's last attempt grows old, the sweep still reports
        it, and it stays not connected rather than going unknown."""
        metrics = ProxyMetrics()
        stale = vcs_readings.VCS_READINGS_STALE_SECONDS
        metrics.set_forge_health([
            self.forge(ok=1, checked_at=time.time() - 30),
            self.forge(provider="gitlab", identity=1, checked_at=time.time() - stale - 60),
        ])
        text = metrics.render()
        self.assertEqual(
            [f'{self.CONNECTED}{{provider="github"}} 1', f'{self.CONNECTED}{{provider="gitlab"}} 0'],
            self.samples(text, self.CONNECTED),
        )
        self.assertIn(f'{self.REPOSITORIES}{{provider="gitlab",state="identity"}} 1', text)
        self.assertEqual(2 * len(vcs_readings.CONNECTION_STATES), len(self.samples(text, self.REPOSITORIES)))
        ages = {line.split('provider="')[1].split('"')[0]: float(line.rsplit(" ", 1)[1]) for line in self.samples(text, self.AGE)}
        self.assertEqual({"github", "gitlab"}, set(ages))
        self.assertGreaterEqual(ages["github"], 30)
        self.assertLess(ages["github"], 90)
        self.assertGreater(ages["gitlab"], stale)

    def test_a_sweep_that_stopped_reporting_leaves_the_ages_alone(self):
        metrics = ProxyMetrics()
        stale = vcs_readings.VCS_READINGS_STALE_SECONDS
        reported = time.time()
        metrics.set_forge_health([self.forge(ok=1, checked_at=reported), self.forge(provider="gitlab", identity=1, checked_at=reported)])
        with mock.patch.object(credential_proxy.time, "time", return_value=reported + stale - 5):
            self.assertEqual(2, len(self.samples(metrics.render(), self.CONNECTED)))
        with mock.patch.object(credential_proxy.time, "time", return_value=reported + stale + 5):
            text = metrics.render()
        self.assertNotIn(self.CONNECTED, text)
        self.assertNotIn(self.REPOSITORIES, text)
        ages = [float(line.rsplit(" ", 1)[1]) for line in self.samples(text, self.AGE)]
        self.assertEqual(2, len(ages))
        self.assertTrue(all(age > stale for age in ages), ages)

    def test_a_new_report_makes_the_series_fresh_again(self):
        metrics = ProxyMetrics()
        stale = vcs_readings.VCS_READINGS_STALE_SECONDS
        first = time.time()
        with mock.patch.object(credential_proxy.time, "time", return_value=first):
            metrics.set_forge_health([self.forge(identity=1, checked_at=first)])
        with mock.patch.object(credential_proxy.time, "time", return_value=first + stale + 5):
            self.assertNotIn(self.CONNECTED, metrics.render())
            metrics.set_forge_health([self.forge(identity=1, checked_at=first)])
            self.assertEqual([f'{self.CONNECTED}{{provider="github"}} 0'], self.samples(metrics.render(), self.CONNECTED))

    def test_the_other_families_are_unchanged_by_a_report(self):
        metrics = ProxyMetrics()
        before = metrics.render()
        metrics.set_forge_health([self.forge(ok=1)])
        after = "\n".join(line for line in metrics.render().splitlines() if "kubeagents_vcs_forge_" not in line) + "\n"
        self.assertEqual(before, after)


class ReadingsMetricTest(_BrokerFixture):
    """The sweep's two readings and its failure counter, as the broker renders them."""

    def outcomes(self, taken_at=None):
        return vcs_readings.OutcomesReading(
            open=3, merged=5, closed=2, taken_at=time.time() if taken_at is None else taken_at
        )

    def details(self, taken_at=None):
        inf = float("inf")
        return vcs_readings.DetailsReading(
            closed_by={"install": 1, "human": 1, "bot": 0},
            touches={
                vcs_readings.Touch("review_approved", "human"): 4,
                vcs_readings.Touch("commit", "bot"): 1,
            },
            buckets={
                "merged": {0.0: 2, 1.0: 3, 2.0: 3, 3.0: 4, 5.0: 4, 8.0: 5, 13.0: 5, 21.0: 5, inf: 5},
                "closed": {0.0: 1, 1.0: 1, 2.0: 2, 3.0: 2, 5.0: 2, 8.0: 2, 13.0: 2, 21.0: 2, inf: 2},
            },
            ignored=1,
            taken_at=time.time() if taken_at is None else taken_at,
            stockout_proposals={"open": 1, "merged": 3, "closed": 1},
        )

    def test_set_readings_renders_the_outcomes_and_details_families_as_gauges(self):
        metrics = CredentialProxyHandler.metrics
        before = metrics.render()
        for name in (
            "kubeagents_vcs_proposals",
            "kubeagents_vcs_stockout_proposals",
            "kubeagents_vcs_readings_age_seconds",
            "kubeagents_vcs_readings_failures_total",
        ):
            self.assertNotIn(name, before, "a family rendered before its first reading")
        metrics.set_readings(self.outcomes(), self.details())
        text = metrics.render()
        families = _parse(text)
        for state, value in (("open", 3), ("merged", 5), ("closed", 2)):
            self.assertEqual(value, _series(families, "kubeagents_vcs_proposals", state=state))
        for state, value in (("open", 1), ("merged", 3), ("closed", 1)):
            self.assertEqual(value, _series(families, "kubeagents_vcs_stockout_proposals", state=state))
        # Closed label set: only `state` appears on kubeagents_vcs_stockout_proposals.
        for label_pairs in families["kubeagents_vcs_stockout_proposals"]:
            self.assertEqual({"state"}, set(dict(label_pairs).keys()))
        for actor, value in (("install", 1), ("human", 1), ("bot", 0)):
            self.assertEqual(value, _series(families, "kubeagents_vcs_proposals_closed_by", actor=actor))
        self.assertEqual(4, _series(families, "kubeagents_vcs_proposal_touches", kind="review_approved", actor="human"))
        self.assertEqual(1, _series(families, "kubeagents_vcs_proposal_touches", kind="commit", actor="bot"))
        per = "kubeagents_vcs_proposal_touches_per_proposal"
        self.assertEqual(2, _series(families, per, outcome="merged", le="0"))
        self.assertEqual(4, _series(families, per, outcome="merged", le="3"))
        self.assertEqual(5, _series(families, per, outcome="merged", le="+Inf"))
        self.assertEqual(2, _series(families, per, outcome="closed", le="+Inf"))
        self.assertEqual(9, len([k for k in families[per] if ("outcome", "merged") in k]))
        self.assertEqual(1, _series(families, "kubeagents_vcs_proposals_ignored"))
        for reading in ("outcomes", "details"):
            age = _series(families, "kubeagents_vcs_readings_age_seconds", reading=reading)
            self.assertIsNotNone(age)
            self.assertGreaterEqual(age, 0)
            self.assertLess(age, 60)
        for name in (
            "kubeagents_vcs_proposals",
            "kubeagents_vcs_proposals_closed_by",
            "kubeagents_vcs_proposal_touches",
            per,
            "kubeagents_vcs_proposals_ignored",
            "kubeagents_vcs_stockout_proposals",
            "kubeagents_vcs_readings_age_seconds",
        ):
            self.assertIn(f"# TYPE {name} gauge", text)
        self.assertNotIn(f"{per}_bucket", text)
        self.assertNotIn(f"{per}_count", text)

    def test_a_withheld_reading_keeps_the_previous_one(self):
        metrics = CredentialProxyHandler.metrics
        metrics.set_readings(self.outcomes(), self.details())
        metrics.set_readings(vcs_readings.OutcomesReading(open=4, merged=6, closed=2, taken_at=time.time()), None)
        families = self.families()
        self.assertEqual(6, _series(families, "kubeagents_vcs_proposals", state="merged"))
        self.assertEqual(1, _series(families, "kubeagents_vcs_proposals_ignored"), "a withheld details reading was dropped")
        self.assertEqual(3, _series(families, "kubeagents_vcs_stockout_proposals", state="merged"), "a withheld details reading dropped stockout counts")

    def test_a_withheld_outcomes_reading_keeps_the_previous_one(self):
        # The other half of the rule: a sweep whose tally failed publishes the
        # details alone, and the last outcomes reading stays served until it
        # is an hour old, not blanked at once.
        metrics = CredentialProxyHandler.metrics
        metrics.set_readings(self.outcomes(), self.details())
        metrics.set_readings(None, self.details())
        families = self.families()
        self.assertEqual(5, _series(families, "kubeagents_vcs_proposals", state="merged"))
        self.assertIsNotNone(_series(families, "kubeagents_vcs_readings_age_seconds", reading="outcomes"))

    def test_an_unknown_failure_reason_is_counted_as_other(self):
        metrics = CredentialProxyHandler.metrics
        metrics.record_reading_failure("a-reason-nobody-declared")
        families = self.families()
        self.assertEqual(1, _series(families, "kubeagents_vcs_readings_failures_total", reason="other"))
        labels = {dict(key).get("reason") for key in families["kubeagents_vcs_readings_failures_total"]}
        self.assertIn("other", labels)
        self.assertNotIn("a-reason-nobody-declared", labels, "an undeclared reason must never become a label")

    def test_only_the_reading_taken_is_rendered(self):
        CredentialProxyHandler.metrics.set_readings(self.outcomes(), None)
        families = self.families()
        self.assertEqual(5, _series(families, "kubeagents_vcs_proposals", state="merged"))
        self.assertIsNotNone(_series(families, "kubeagents_vcs_readings_age_seconds", reading="outcomes"))
        self.assertIsNone(_series(families, "kubeagents_vcs_readings_age_seconds", reading="details"))
        for name in (
            "kubeagents_vcs_proposals_closed_by",
            "kubeagents_vcs_proposal_touches",
            "kubeagents_vcs_proposals_ignored",
            "kubeagents_vcs_stockout_proposals",
        ):
            self.assertNotIn(name, families)

    def test_a_stale_reading_is_omitted_and_its_age_gauge_is_not(self):
        stale = time.time() - vcs_readings.VCS_READINGS_STALE_SECONDS - 10
        CredentialProxyHandler.metrics.set_readings(self.outcomes(taken_at=stale), self.details())
        families = self.families()
        self.assertNotIn("kubeagents_vcs_proposals", families, "an hour-old outcomes reading was rendered as current")
        age = _series(families, "kubeagents_vcs_readings_age_seconds", reading="outcomes")
        self.assertGreaterEqual(age, vcs_readings.VCS_READINGS_STALE_SECONDS)
        self.assertEqual(1, _series(families, "kubeagents_vcs_proposals_ignored"), "a fresh details reading went with the stale one")
        self.assertEqual(3, _series(families, "kubeagents_vcs_stockout_proposals", state="merged"))

        CredentialProxyHandler.metrics.set_readings(None, self.details(taken_at=stale))
        families = self.families()
        for name in (
            "kubeagents_vcs_proposals_closed_by",
            "kubeagents_vcs_proposal_touches",
            "kubeagents_vcs_proposal_touches_per_proposal",
            "kubeagents_vcs_proposals_ignored",
            "kubeagents_vcs_stockout_proposals",
        ):
            self.assertNotIn(name, families)
        self.assertIsNotNone(_series(families, "kubeagents_vcs_readings_age_seconds", reading="details"))

    def test_the_failure_counter_carries_every_reason(self):
        metrics = CredentialProxyHandler.metrics
        reasons = (
            "forge", "identity", "truncated", "detail_truncated", "rate_limited", "warming", "quota_floor", "held",
        )
        for reason in reasons:
            metrics.record_reading_failure(reason)
        metrics.record_reading_failure("rate_limited")
        text = metrics.render()
        families = _parse(text)
        self.assertIn("# TYPE kubeagents_vcs_readings_failures_total counter", text)
        for reason in reasons:
            expected = 2 if reason == "rate_limited" else 1
            self.assertEqual(expected, _series(families, "kubeagents_vcs_readings_failures_total", reason=reason))
        self.assertNotIn("kubeagents_vcs_readings_age_seconds", families, "a failure rendered an age with no reading")

    def test_the_two_old_counters_are_gone(self):
        metrics = CredentialProxyHandler.metrics
        metrics.set_readings(self.outcomes(), self.details())
        text = metrics.render()
        self.assertNotIn("kubeagents_vcs_proposals_merged_total", text)
        self.assertNotIn("kubeagents_vcs_proposals_closed_unmerged_total", text)
        for name in ("VCS_MERGED_METRIC", "VCS_CLOSED_UNMERGED_METRIC"):
            self.assertFalse(hasattr(credential_proxy, name), name)
        for name in ("record_merged", "record_closed_unmerged"):
            self.assertFalse(hasattr(metrics, name), name)
        broker = credential_proxy.build_vcs_broker(CredentialProxyHandler.executor)
        for name in ("merge_observer", "close_observer", "started_at"):
            self.assertFalse(hasattr(broker, name), name)


class ForgePaceWiringTest(_BrokerFixture):
    """The broker's budget is handed the repository counter and where its figure came from."""

    def test_the_broker_is_built_with_the_counter_and_the_figures_source(self):
        for value, source in (("5000", "configured"), ("", "default")):
            with self.subTest(value=value), mock.patch.dict(os.environ, {forge_budget.CALLS_PER_HOUR_ENV: value}):
                broker = credential_proxy.build_vcs_broker(CredentialProxyHandler.executor)
            self.assertEqual(source, broker.forge_budget._source)
            with mock.patch.object(credential_proxy, "forge_pace_repositories", return_value={"h": 3}) as counter:
                self.assertEqual({"h": 3}, broker.forge_budget.repositories())
            counter.assert_called_once_with(broker.registry)


class MetricsListenerTest(unittest.TestCase):
    def setUp(self):
        previous = CredentialProxyHandler.__dict__.get("metrics")
        self.addCleanup(setattr, CredentialProxyHandler, "metrics", previous)
        CredentialProxyHandler.metrics = ProxyMetrics()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MetricsHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    def test_metrics_are_served_unauthenticated_in_the_text_exposition(self):
        CredentialProxyHandler.metrics.record_tool("kubectl", "get", "success")
        CredentialProxyHandler.metrics.observe_duration("kubectl", 0.24)
        with urllib.request.urlopen(self.endpoint + "/metrics") as response:
            self.assertEqual(200, response.status)
            self.assertEqual(credential_proxy.METRICS_CONTENT_TYPE, response.headers["Content-Type"])
            self.assertNotIn("Python", response.headers.get("Server", ""))
            body = response.read().decode("utf-8")
        families = _parse(body)
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="success"))
        # Cumulative buckets, in bound order, ending at the count.
        buckets = [
            _series(families, "kubeagents_tool_execution_duration_seconds_bucket", tool="kubectl", le=str(bound), **INTERACTIVE)
            for bound in credential_proxy.TOOL_DURATION_BUCKETS
        ]
        self.assertEqual(buckets, sorted(buckets))
        self.assertEqual(0, buckets[0])
        self.assertEqual(1, buckets[-1])
        self.assertEqual(1, _series(families, "kubeagents_tool_execution_duration_seconds_bucket", tool="kubectl", le="+Inf", **INTERACTIVE))
        self.assertAlmostEqual(0.24, _series(families, "kubeagents_tool_execution_duration_seconds_sum", tool="kubectl", **INTERACTIVE))
        self.assertIn("# HELP kubeagents_credential_proxy_requests_total", body)

    def test_the_listener_serves_nothing_else(self):
        for path in ("/", "/healthz", "/v1/exec", "/metrics/../v1/exec"):
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(self.endpoint + path)
                self.assertEqual(404, caught.exception.code)

    def test_a_scrape_starts_nothing(self):
        """The readings are taken on the sweep's timer; a scrape only renders
        what the last attempt left, so it never starts an attempt or a forge call."""
        with mock.patch.object(vcs_readings.ReadingsSweep, "run_once", autospec=True) as run_once, \
                mock.patch.object(vcs_readings.ReadingsSweep, "start", autospec=True) as start, \
                mock.patch.object(credential_proxy, "sweep_transport_for") as transport_for:
            before = {thread.name for thread in threading.enumerate()}
            for _ in range(3):
                urllib.request.urlopen(self.endpoint + "/metrics").read()
            after = {thread.name for thread in threading.enumerate()}
        run_once.assert_not_called()
        start.assert_not_called()
        transport_for.assert_not_called()
        self.assertNotIn(vcs_readings.THREAD_NAME, after - before)

    def test_a_scrape_writes_no_access_log_line(self):
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured), self.assertNoLogs(credential_proxy.LOGGER, level="DEBUG"):
            urllib.request.urlopen(self.endpoint + "/metrics").read()
        self.assertEqual("", captured.getvalue())

    def test_the_process_start_time_is_exported_once_and_never_moves(self):
        """The gauge the operator's usage poller reads: a plausible time, typed, constant across scrapes."""
        first = _parse(urllib.request.urlopen(self.endpoint + "/metrics").read().decode("utf-8"))
        second = _parse(urllib.request.urlopen(self.endpoint + "/metrics").read().decode("utf-8"))
        start = _series(first, credential_proxy.PROCESS_START_TIME_METRIC)
        self.assertIsNotNone(start, "no process_start_time_seconds line")
        self.assertEqual(start, credential_proxy.PROCESS_START_TIME_SECONDS)
        self.assertEqual(start, _series(second, credential_proxy.PROCESS_START_TIME_METRIC))
        self.assertLess(abs(time.time() - start), 24 * 3600, "the start time is not this process's")
        body = urllib.request.urlopen(self.endpoint + "/metrics").read().decode("utf-8")
        self.assertIn(f"# TYPE {credential_proxy.PROCESS_START_TIME_METRIC} gauge", body)

    def test_two_scrapes_of_an_idle_registry_are_identical(self):
        first = urllib.request.urlopen(self.endpoint + "/metrics").read()
        second = urllib.request.urlopen(self.endpoint + "/metrics").read()
        self.assertEqual(first, second)

    def _hung_up_peer(self, request_line):
        """A handler whose peer has gone: the request is readable, every write fails."""
        class _Gone:
            def write(self, data):
                raise BrokenPipeError()

            def flush(self):
                return None

        self.addCleanup(
            _BrokerFixture._restore, "metrics", "metrics" in CredentialProxyHandler.__dict__, CredentialProxyHandler.__dict__.get("metrics")
        )
        CredentialProxyHandler.metrics = ProxyMetrics()
        handler = MetricsHandler.__new__(MetricsHandler)
        handler.client_address = ("127.0.0.1", 0)
        handler.rfile = io.BytesIO(request_line + b"\r\nHost: broker\r\n\r\n")
        handler.wfile = _Gone()
        return handler

    def test_a_scrape_the_collector_abandons_is_not_a_traceback(self):
        handler = self._hung_up_peer(b"GET /metrics HTTP/1.1")
        with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
            handler.handle_one_request()
        self.assertTrue(handler.close_connection)
        self.assertTrue(any("metrics request not answered" in line and "BrokenPipeError" in line for line in logs.output), logs.output)

    def test_a_hung_up_peer_on_any_other_path_is_not_a_traceback_either(self):
        # The 404 is written by send_error, outside do_GET's own lines; the
        # guard sits above both, so a probe at `/` from a peer that leaves is
        # the same debug line.
        handler = self._hung_up_peer(b"GET / HTTP/1.1")
        with self.assertLogs(credential_proxy.LOGGER, level="DEBUG") as logs:
            handler.handle_one_request()
        self.assertTrue(handler.close_connection)
        self.assertTrue(any("metrics request not answered" in line for line in logs.output), logs.output)


class ListenerBoundsTest(unittest.TestCase):
    """The listener shares the process with the credentialed handler, so a peer
    that reaches the port gets at most METRICS_MAX_CONNECTIONS threads for at most
    METRICS_CONNECTION_DEADLINE_SECONDS each, whatever it sends."""

    _DEADLINE = 1
    _GRACE = 5

    def _listener(self, timeout, **overrides):
        for name, value in overrides.items():
            patcher = mock.patch.object(credential_proxy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The per-recv timeout MetricsHandler.setup() applies; short where the
        # test is about an idle peer, long where the holders must stay parked.
        timeout_patch = mock.patch.object(MetricsHandler, "timeout", timeout)
        timeout_patch.start()
        self.addCleanup(timeout_patch.stop)
        server = credential_proxy.start_metrics_listener("127.0.0.1", 0)
        self.assertIsInstance(server, credential_proxy.MetricsServer)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def _connect(self, port):
        sock = socket.create_connection(("127.0.0.1", port), timeout=self._GRACE)
        self.addCleanup(sock.close)
        return sock

    @staticmethod
    def _closed_by_server(sock):
        """True once the server has closed the connection: a read returns EOF or fails.

        The client's own timeout is not a close: it is re-raised, so a server
        that parks a connection unanswered fails the test instead of passing it.
        """
        try:
            return sock.recv(1) == b""
        except TimeoutError:
            raise
        except OSError:
            return True

    def test_an_idle_peer_is_dropped_at_the_deadline(self):
        # The per-recv timeout is long here, so the deadline timer is the only
        # thing that can end the connection.
        port = self._listener(self._GRACE, METRICS_CONNECTION_DEADLINE_SECONDS=self._DEADLINE)
        sock = self._connect(port)
        self.assertTrue(self._closed_by_server(sock))

    def test_a_trickling_peer_is_cut_off_at_the_deadline(self):
        port = self._listener(self._DEADLINE, METRICS_CONNECTION_DEADLINE_SECONDS=self._DEADLINE)
        sock = self._connect(port)
        sock.sendall(b"GET /metr")
        started = time.monotonic()
        cut = False
        while time.monotonic() - started < self._GRACE:
            time.sleep(self._DEADLINE / 5)
            try:
                sock.sendall(b"i")
            except OSError:
                cut = True
                break
            sock.settimeout(0.1)
            try:
                if sock.recv(1) == b"":
                    cut = True
                    break
            except TimeoutError:
                continue
            except OSError:
                cut = True
                break
        self.assertTrue(cut, "a peer sending one byte at a time held its thread past the deadline")

    def test_connections_past_the_cap_are_closed_unserved_and_slots_come_back(self):
        port = self._listener(self._GRACE, METRICS_MAX_CONNECTIONS=2, METRICS_CONNECTION_DEADLINE_SECONDS=self._GRACE)
        holders = [self._connect(port) for _ in range(2)]
        time.sleep(1)  # let the listener accept both and park a thread on each
        extra = self._connect(port)
        extra.sendall(b"GET /metrics HTTP/1.1\r\nHost: broker\r\n\r\n")
        self.assertTrue(self._closed_by_server(extra), "a third connection was served past the cap")
        for holder in holders:
            holder.close()
        time.sleep(0.5)  # the parked threads notice EOF and release their slots
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=self._GRACE) as response:
            self.assertEqual(200, response.status)


class ListenerStartTest(unittest.TestCase):
    def test_an_occupied_port_is_logged_not_raised(self):
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen(1)
            port = holder.getsockname()[1]
            with self.assertLogs(credential_proxy.LOGGER, level="ERROR") as logs:
                self.assertIsNone(credential_proxy.start_metrics_listener("127.0.0.1", port))
        self.assertTrue(any("ALERT" in line and "/metrics" in line for line in logs.output), logs.output)

    def test_a_port_beyond_the_range_is_logged_not_raised(self):
        # bind() raises OverflowError, not OSError, for this; the guard has
        # to hold for any int or the broker dies at boot with it.
        with self.assertLogs(credential_proxy.LOGGER, level="ERROR") as logs:
            self.assertIsNone(credential_proxy.start_metrics_listener("127.0.0.1", 70000))
        self.assertTrue(any("ALERT" in line and "OverflowError" in line for line in logs.output), logs.output)

    def test_a_free_port_is_served_on_a_daemon_thread(self):
        server = credential_proxy.start_metrics_listener("127.0.0.1", 0)
        self.assertIsNotNone(server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/metrics") as response:
            self.assertEqual(200, response.status)

    def test_a_value_that_is_not_an_integer_disables_the_listener_and_says_so(self):
        with mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            with mock.patch.dict(os.environ, {credential_proxy.METRICS_PORT_ENV: "8766a"}):
                with self.assertLogs(credential_proxy.LOGGER, level="ERROR") as logs:
                    self.assertEqual(0, credential_proxy.parse_args().metrics_port)
        self.assertTrue(any("ALERT" in line and "8766a" in line for line in logs.output), logs.output)

    def test_the_port_comes_from_the_operators_variable_and_defaults_off(self):
        with mock.patch.object(sys, "argv", ["credential_proxy.py"]):
            with mock.patch.dict(os.environ, {credential_proxy.METRICS_PORT_ENV: ""}):
                self.assertEqual(0, credential_proxy.parse_args().metrics_port)
            with mock.patch.dict(os.environ, {credential_proxy.METRICS_PORT_ENV: "8766"}):
                self.assertEqual(8766, credential_proxy.parse_args().metrics_port)
            os.environ.pop(credential_proxy.METRICS_PORT_ENV, None)
            self.assertEqual(0, credential_proxy.parse_args().metrics_port)


_REPO_ROOT = Path(__file__).resolve().parents[3]
_OPERATOR_MANIFESTS = _REPO_ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_manifests.go"
_ENVOY_CONFIG = _REPO_ROOT / "deploy" / "shared" / "envoy-credential-proxy.yaml"


class OperatorContractTest(unittest.TestCase):
    """The operator sets the variable the runtime reads: one name, pinned from
    the runtime's side. The operator's own test pins its literal; without this
    a rename on either side keeps both suites green while the broker logs
    `metrics listener disabled` under a declared port and an open policy."""

    def test_the_operator_names_the_variable_the_runtime_reads(self):
        manifests = _OPERATOR_MANIFESTS.read_text()
        self.assertRegex(
            manifests,
            r'credentialProxyMetricsPortEnv\s*=\s*"' + re.escape(credential_proxy.METRICS_PORT_ENV) + '"',
            f"the operator does not set {credential_proxy.METRICS_PORT_ENV}; the listener is never switched on",
        )

    def test_the_credentialed_port_has_one_number_across_operator_envoy_and_runtime(self):
        # _metrics_port_refusal compares the metrics port against args.port, so
        # args.port has to be the port Envoy binds in front of the socket. The
        # operator sets it from credentialProxyPort, Envoy's config carries the
        # literal, and the runtime's default is the fallback for a hand run:
        # one number, or the refusal guards the wrong port. The config has two
        # listeners, so the number is read off the credentialed one by name
        # rather than off whichever port_value comes first.
        manifests = _OPERATOR_MANIFESTS.read_text()
        self.assertRegex(manifests, r'credentialProxyPortEnv\s*=\s*"CREDENTIAL_PROXY_PORT"')
        operator_port = int(re.search(r"^\s*credentialProxyPort\s*=\s*(\d+)", manifests, re.MULTILINE).group(1))
        listeners = yaml.safe_load(_ENVOY_CONFIG.read_text())["static_resources"]["listeners"]
        credentialed = next(listener for listener in listeners if listener["name"] == "credential_proxy")
        envoy_port = int(credentialed["address"]["socket_address"]["port_value"])
        with mock.patch.object(sys, "argv", ["credential_proxy.py"]), mock.patch.dict(os.environ):
            os.environ.pop("CREDENTIAL_PROXY_PORT", None)
            runtime_default = credential_proxy.parse_args().port
        self.assertEqual(
            (operator_port, operator_port), (envoy_port, runtime_default),
            f"operator {operator_port}, Envoy {envoy_port}, runtime default {runtime_default}: the refusal guards a port nobody binds",
        )


class LabelDerivationTest(unittest.TestCase):
    def test_tool_and_subcommand_labels(self):
        cases = {
            ("kubectl", "get", "pods"): ("kubectl", "get"),
            ("kubectl", "--namespace", "foo", "get", "pods"): ("kubectl", "get"),
            ("kubectl", "rollout", "status", "deploy/x"): ("kubectl", "rollout"),
            ("kubectl", "apply", "-f", "x.yaml"): ("kubectl", "apply"),
            ("kubectl", "--nosuchflag", "x", "get"): ("kubectl", "other"),
            ("kubectl", "gett", "pods"): ("kubectl", "other"),
            ("kubectl",): ("kubectl", "none"),
            ("gcloud", "container", "clusters", "get-credentials", "c"): ("gcloud", "container"),
            ("gcloud", "beta", "compute", "instances", "list"): ("gcloud", "compute"),
            ("gcloud",): ("gcloud", "none"),
            ("git", "-C", "/tmp/x", "status"): ("git", "status"),
            ("git", "rev-parse", "HEAD"): ("git", "rev-parse"),
            ("git", "not-a-verb"): ("git", "other"),
            ("gh", "pr", "list"): ("gh", "pr"),
            ("gh", "--version"): ("gh", "none"),
            ("bash", "-c", "id"): ("other", "other"),
        }
        for argv, want in cases.items():
            with self.subTest(argv=argv):
                self.assertEqual(want, credential_proxy._tool_labels(list(argv)))

    def test_every_vocabulary_word_is_a_valid_label(self):
        for tool in ("kubectl", "gcloud", "git", "gh"):
            for word in credential_proxy._subcommand_vocabulary(tool):
                with self.subTest(tool=tool, word=word):
                    self.assertRegex(word, _WORD_LABEL)

    def test_endpoint_labels(self):
        cases = {
            "/v1/exec": "/v1/exec",
            "/v1/chat/events": "/v1/chat",
            "/v1/chat/a2a/events": "/v1/chat/a2a",
            "/v1/chat/api": "/v1/chat/api",
            "/v1/chat/teams/events": "/v1/chat/teams/events",
            "/v1/chat/teams/events/ack": "/v1/chat/teams/events",
            "/v1/chat/teams/socket": "/v1/chat/teams/socket",
            "/v1/chat/teams/api": "/v1/chat/teams",
            "/v1/gcp/monitoring.googleapis.com/v3/x?y=z": "/v1/gcp",
            "/v1/watcher/gcp/pubsub.googleapis.com/v1/projects/p/subscriptions/s:pull": "/v1/watcher/gcp",
            "/v1/pubsub/gcp/pubsub.googleapis.com/v1/projects/p/subscriptions/s:pull": "/v1/pubsub/gcp",
            "/v1/vcs/push": "/v1/vcs",
            "/v1/forge/refresh": "/v1/forge",
            "/healthz": "/healthz",
            "/metrics": "other",
            "": "other",
            "/v1/chatter": "other",
        }
        for path, want in cases.items():
            with self.subTest(path=path):
                self.assertEqual(want, credential_proxy._endpoint_label(path))


class RegistryTest(unittest.TestCase):
    def test_concurrent_increments_are_not_lost(self):
        metrics = ProxyMetrics()
        per_thread, threads = 500, 8

        def work():
            for _ in range(per_thread):
                metrics.record_tool("kubectl", "get", "success")
                metrics.observe_duration("kubectl", 0.01)
                metrics.record_request("/v1/exec", "200")

        workers = [threading.Thread(target=work) for _ in range(threads)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        families = _parse(metrics.render())
        self.assertEqual(per_thread * threads, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="success"))
        self.assertEqual(per_thread * threads, _series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))
        self.assertEqual(per_thread * threads, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="/v1/exec", status_code="200"))

    def test_label_values_are_escaped(self):
        metrics = ProxyMetrics()
        metrics.record_request('quote"back\\slash\nnewline', "200")
        rendered = metrics.render()
        self.assertIn('endpoint="quote\\"back\\\\slash\\nnewline"', rendered)
        self.assertEqual(1, len([line for line in rendered.splitlines() if line.startswith("kubeagents_credential_proxy_requests_total{")]))


@contextlib.contextmanager
def _refusing_slot(exc):
    """A request slot that refuses on entry the way the real one does when the
    broker is saturated or the queued caller has gone."""
    raise exc
    yield  # pragma: no cover


class NeverStartedCommandTest(unittest.TestCase):
    """Two outcomes end a command before it starts: the slots stay full for the
    whole wait (a 503), or the caller hangs up while queued (no response at all).
    Both are counted and neither is timed; the busy one is its own status so a
    saturated broker reads as saturated rather than as failing commands."""

    class _Idle:
        ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES

        def git_lease_violation(self, argv, cwd):
            return None

        def execute(self, *args, **kwargs):
            raise AssertionError("a command that never got a slot must not run")

    def _serve_refusing(self, exc):
        names = ("executor", "policy", "metrics", "max_request_bytes", "enforce_read_only", "authenticator", "_request_slot")
        previous = {name: CredentialProxyHandler.__dict__.get(name) for name in names}
        for name, value in previous.items():
            self.addCleanup(setattr, CredentialProxyHandler, name, value)
        CredentialProxyHandler.executor = self._Idle()
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.metrics = ProxyMetrics()
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = credential_proxy.NullAuthenticator()
        CredentialProxyHandler._request_slot = lambda handler, klass=None: _refusing_slot(exc)
        server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/v1/exec",
            data=json.dumps({"requestId": "req-n", "argv": ["kubectl", "get", "pods"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

    def test_a_saturated_broker_counts_the_command_as_busy_and_does_not_time_it(self):
        request = self._serve_refusing(credential_proxy.CommandSlotUnavailable("limit of 8 concurrent commands"))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(503, caught.exception.code)
        families = _parse(CredentialProxyHandler.metrics.render())
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="busy"))
        self.assertIsNone(_series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="/v1/exec", status_code="503"))

    def test_a_caller_that_leaves_the_queue_is_counted_as_abandoned(self):
        request = self._serve_refusing(credential_proxy.CallerHungUp())
        # Nothing is written back, so the client sees the connection close.
        with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
            urllib.request.urlopen(request, timeout=5)
        families = _parse(CredentialProxyHandler.metrics.render())
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="abandoned"))
        self.assertIsNone(_series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))


class FaultOutcomeTest(unittest.TestCase):
    """The two outcomes that end in the route's exception handlers: a scoped
    service-account pool with no member for the request, answered 403 as a
    refusal, and a broker fault, answered 500. Both are counted before the
    response is written and neither is timed, since the command never ran."""

    class _Raising:
        ALLOWED_EXECUTABLES = CommandExecutor.ALLOWED_EXECUTABLES

        def __init__(self, exc):
            self.exc = exc

        def git_lease_violation(self, argv, cwd):
            return None

        def execute(self, *args, **kwargs):
            raise self.exc

    def _post_with(self, exc):
        names = ("executor", "policy", "metrics", "max_request_bytes", "enforce_read_only", "authenticator")
        previous = {name: CredentialProxyHandler.__dict__.get(name) for name in names}
        for name, value in previous.items():
            self.addCleanup(setattr, CredentialProxyHandler, name, value)
        CredentialProxyHandler.executor = self._Raising(exc)
        CredentialProxyHandler.policy = Policy(rules=[], blocked_message="blocked")
        CredentialProxyHandler.metrics = ProxyMetrics()
        CredentialProxyHandler.max_request_bytes = 65536
        CredentialProxyHandler.enforce_read_only = True
        CredentialProxyHandler.authenticator = credential_proxy.NullAuthenticator()
        server = ThreadingHTTPServer(("127.0.0.1", 0), CredentialProxyHandler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/v1/exec",
            data=json.dumps({"requestId": "req-f", "argv": ["kubectl", "get", "pods"]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def test_a_pool_refusal_counts_as_blocked(self):
        status, body = self._post_with(scoped_sa_pool.PoolRefusal("no scoped service account for project p (cluster projects/p/locations/l/clusters/c): refused; the broker will not fall back to the ambient credential. Declare the project in spec.scope and apply, or exclude the cluster."))
        self.assertEqual(403, status)
        self.assertEqual("gcp.scoped-sa.unmapped-scope", body.get("rule"))
        families = _parse(CredentialProxyHandler.metrics.render())
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="blocked"))
        self.assertIsNone(_series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))

    def test_a_broker_fault_counts_as_error(self):
        status, _ = self._post_with(RuntimeError("boom"))
        self.assertEqual(500, status)
        families = _parse(CredentialProxyHandler.metrics.render())
        self.assertEqual(1, _series(families, "kubeagents_tool_invocations_total", tool="kubectl", subcommand="get", status="error"))
        self.assertIsNone(_series(families, "kubeagents_tool_execution_duration_seconds_count", tool="kubectl", **INTERACTIVE))
        self.assertEqual(1, _series(families, "kubeagents_credential_proxy_requests_total", endpoint="/v1/exec", status_code="500"))


class PolicyReadCoverageTest(unittest.TestCase):
    """Every read the policy tables allow labels as itself, so a panel over the
    policy's own vocabulary sees every allowed command and `other` means what it
    says. The gcloud table has entries that start with a release track, and the
    label skips the track the way the policy does."""

    def test_every_kubectl_read_verb_labels_as_itself(self):
        for verb in sorted(command_policy.KUBECTL_READ_VERBS):
            with self.subTest(verb=verb):
                self.assertEqual(("kubectl", verb[0]), credential_proxy._tool_labels(["kubectl", *verb]))

    def test_every_gcloud_read_command_labels_by_its_group(self):
        for command in sorted(command_policy.GCLOUD_READ_COMMANDS):
            with self.subTest(command=command):
                group = command_policy._gcloud_surface(list(command))
                self.assertNotIn(group, command_policy._GCLOUD_RELEASE_TRACKS)
                self.assertEqual(("gcloud", group), credential_proxy._tool_labels(["gcloud", *command]))
        vocabulary = credential_proxy._subcommand_vocabulary("gcloud")
        self.assertFalse(vocabulary & command_policy._GCLOUD_RELEASE_TRACKS, "a release track is never a label")

    def test_every_git_verb_a_gate_reads_labels_as_itself(self):
        # The lease gate's list and the vcs door's list are the vocabulary's
        # sources, so a verb either refuses or runs under its own name.
        verbs = (credential_proxy.GIT_MUTATING_SUBCOMMANDS
                 | credential_proxy.VCS_GIT_SUBCOMMANDS | credential_proxy.GIT_READ_SUBCOMMANDS)
        for verb in sorted(verbs):
            with self.subTest(verb=verb):
                self.assertEqual(("git", verb), credential_proxy._tool_labels(["git", verb]))

    def test_a_forge_cli_without_a_vocabulary_reads_other_not_another_tools_verbs(self):
        allowed = set(CommandExecutor.ALLOWED_EXECUTABLES) | {"glab"}
        with mock.patch.object(CommandExecutor, "ALLOWED_EXECUTABLES", allowed):
            self.assertEqual(("glab", credential_proxy.LABEL_OTHER), credential_proxy._tool_labels(["glab", "pr", "list"]))
            self.assertEqual(("gh", "pr"), credential_proxy._tool_labels(["gh", "pr", "list"]))

    def test_a_forge_clis_global_flags_are_stepped_over(self):
        self.assertEqual(("gh", "pr"), credential_proxy._tool_labels(["gh", "-R", "owner/repo", "pr", "list"]))
        self.assertEqual(("gh", "issue"), credential_proxy._tool_labels(["gh", "--repo=owner/repo", "issue", "view", "1"]))
        self.assertEqual(("gh", credential_proxy.SUBCOMMAND_NONE), credential_proxy._tool_labels(["gh", "--repo", "owner/repo"]))


class ServeWiringTest(unittest.TestCase):
    """serve() is the one place the operator's port becomes a listener: the
    parsed port has to reach start_metrics_listener, and a value that is no port
    has to be refused there by name rather than left to bind()."""

    class _Stop(Exception):
        pass

    def setUp(self):
        for attribute in _SERVE_SHARES:
            self.addCleanup(setattr, CredentialProxyHandler, attribute, getattr(CredentialProxyHandler, attribute))

    def _serve(self, metrics_port, env_value=None, started=None, unix_server=None, health_port=0, health_started=None, host="127.0.0.1"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        policy_path = Path(tmp.name) / "policy.json"
        policy_path.write_text(json.dumps({"blockedMessage": "blocked", "rules": []}), encoding="utf-8")
        args = types.SimpleNamespace(
            policy=str(policy_path),
            host=host,
            port=0,
            unix_socket=str(Path(tmp.name) / "backend.sock"),
            timeout_seconds=5,
            max_request_bytes=1 << 20,
            max_output_bytes=1 << 20,
            state_dir=str(Path(tmp.name) / "state"),
            role="full",
            metrics_port=metrics_port,
            health_port=health_port,
        )
        environment = {
            "API_SERVER_EXTERNAL_KEY": "external",
            "CREDENTIAL_PROXY_BOOTSTRAP_COMMAND": "",
            "CREDENTIAL_PROXY_SCOPED_SA_POOL": "0",
        }
        if env_value is not None:
            environment[credential_proxy.METRICS_PORT_ENV] = env_value
        bound = []
        owner = self

        def stop(server):
            bound.append(server)
            raise owner._Stop

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                pass

        started = started if started is not None else mock.MagicMock(return_value=None)
        health_started = health_started if health_started is not None else mock.MagicMock(return_value=None)
        unix_server = unix_server if unix_server is not None else credential_proxy.ThreadingUnixHTTPServer
        try:
            with mock.patch.dict(os.environ, environment, clear=True), \
                    mock.patch.object(credential_proxy, "ThreadingUnixHTTPServer", unix_server), \
                    mock.patch.object(credential_proxy, "ThreadingTCPHTTPServer", mock.MagicMock()), \
                    mock.patch.object(credential_proxy.threading, "Thread", FakeThread), \
                    mock.patch.object(credential_proxy.ThreadingUnixHTTPServer, "serve_forever", stop), \
                    mock.patch.object(credential_proxy, "start_metrics_listener", started), \
                    mock.patch.object(credential_proxy, "start_health_listener", health_started), \
                    self.assertLogs(credential_proxy.LOGGER, level="INFO") as logs:
                with self.assertRaises(self._Stop):
                    credential_proxy.serve(args)
        finally:
            for server in bound:
                server.server_close()
        return started, logs.output

    def test_the_parsed_port_reaches_the_listener(self):
        started, _ = self._serve(8766, host=_PROBE_HOST)
        started.assert_called_once_with(_PROBE_HOST, 8766)

    def test_a_value_that_is_no_port_is_refused_by_name_and_never_bound(self):
        started, logs = self._serve(70000)
        started.assert_not_called()
        self.assertTrue(
            any("ALERT" in line and credential_proxy.METRICS_PORT_ENV in line and "70000" in line for line in logs),
            logs,
        )

    def test_the_listener_opens_after_the_credentialed_server_holds_its_socket(self):
        # The order is the guarantee: whatever port the metrics listener is
        # given, a collision then costs the metrics and never the commands.
        order = []

        class _Recording(credential_proxy.ThreadingUnixHTTPServer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                order.append("credentialed")

        started = mock.MagicMock(side_effect=lambda *args: order.append("metrics"))
        self._serve(8766, started=started, unix_server=_Recording)
        self.assertEqual(["credentialed", "metrics"], order)

    def test_the_credentialed_port_is_refused_by_name_and_never_bound(self):
        # The harness serves on the socket, where Envoy holds port 8765 in the
        # shipped layout; the refusal has to hold there too.
        args_port = 8765
        envoy = {8765: "credential_proxy", 8768: "credential_health"}
        refusal = credential_proxy._metrics_port_refusal(args_port, types.SimpleNamespace(port=args_port, unix_socket="/run/backend.sock"), envoy)
        self.assertIn("8765", refusal)
        self.assertIn("credentialed", refusal)
        self.assertIsNone(credential_proxy._metrics_port_refusal(8766, types.SimpleNamespace(port=args_port, unix_socket=""), envoy))
        self.assertIn("credentialed", credential_proxy._metrics_port_refusal(args_port, types.SimpleNamespace(port=args_port, unix_socket=""), envoy))
        self.assertIn("1-65535", credential_proxy._metrics_port_refusal(70000, types.SimpleNamespace(port=args_port, unix_socket=""), envoy))
        # Envoy's other listener, the readiness probe's: refused by Envoy's
        # name for it, and not refused when no config told the broker of it.
        refusal = credential_proxy._metrics_port_refusal(8768, types.SimpleNamespace(port=args_port, unix_socket=""), envoy)
        self.assertIn("Envoy", refusal)
        self.assertIn("credential_health", refusal)
        self.assertIsNone(credential_proxy._metrics_port_refusal(8768, types.SimpleNamespace(port=args_port, unix_socket=""), {}))

    def test_a_metrics_port_envoy_holds_is_refused_by_name_and_never_bound(self):
        # serve() reads the ports off the shipped config itself; 8768 is the
        # readiness probe's listener there, which the operator never gives the
        # metrics listener, so this is the hand-edit case the refusal is for.
        with mock.patch.object(credential_proxy, "ENVOY_CONFIG_PATHS", (_ENVOY_CONFIG,)):
            started, logs = self._serve(8768)
        started.assert_not_called()
        self.assertTrue(
            any("ALERT" in line and credential_proxy.METRICS_PORT_ENV in line and "credential_health" in line and "8768" in line for line in logs),
            logs,
        )

    def test_a_zero_or_refused_port_is_reported_as_what_it_is(self):
        # Three ways to arrive at 0, three different things an operator
        # should read: unset, set to 0, or refused above as no integer.
        for env_value, expected in ((None, "is unset"), ("0", "'0'"), ("8766a", "'8766a'")):
            with self.subTest(env_value=env_value):
                started, logs = self._serve(0, env_value)
                started.assert_not_called()
                self.assertTrue(any("metrics listener disabled" in line and expected in line for line in logs), logs)
                if env_value is not None:
                    self.assertFalse(any("metrics listener disabled" in line and "is unset" in line for line in logs), logs)

    def test_the_health_port_reaches_its_listener_after_the_credentialed_server(self):
        order = []

        class _Recording(credential_proxy.ThreadingUnixHTTPServer):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                order.append("credentialed")

        health_started = mock.MagicMock(side_effect=lambda *args: order.append("health"))
        # A host that is not loopback: the listener binds on the metrics
        # host, the pod IP in the operator's layout, which is what a kubelet
        # probe reaches; a regression to a hard-coded loopback bind would
        # pass an assertion made with the loopback address.
        self._serve(8766, unix_server=_Recording, health_port=8767, health_started=health_started, host=_PROBE_HOST)
        health_started.assert_called_once_with(_PROBE_HOST, 8767)
        self.assertEqual(["credentialed", "health"], order)

    def test_a_health_port_the_other_listeners_hold_is_refused_by_name_and_never_bound(self):
        for health_port, named in ((8766, "metrics"), (8768, "credential_health"), (0, None), (70000, "1-65535")):
            with self.subTest(health_port=health_port):
                health_started = mock.MagicMock()
                with mock.patch.object(credential_proxy, "ENVOY_CONFIG_PATHS", (_ENVOY_CONFIG,)):
                    started, logs = self._serve(8766, health_port=health_port, health_started=health_started)
                health_started.assert_not_called()
                if named is None:
                    self.assertTrue(any("health listener disabled" in line for line in logs), logs)
                else:
                    self.assertTrue(
                        any("ALERT" in line and credential_proxy.HEALTH_PORT_ENV in line and named in line for line in logs),
                        logs,
                    )

    def test_serve_sets_the_thread_cap_and_leaves_the_stack_size_alone(self):
        # _serve clears the environment, so the reader is stood in for; the
        # reader itself is ThreadCapTest's. The stack size stays the
        # platform's: a smaller one overflows under the C recursion the
        # shipped interpreter permits on a nested JSON body.
        with mock.patch.object(credential_proxy.threading, "stack_size") as stack_size, \
                mock.patch.object(credential_proxy, "thread_cap_from_env", return_value=12):
            self.addCleanup(setattr, credential_proxy.ThreadCap, "max_threads", credential_proxy.ThreadCap.max_threads)
            self._serve(8766)
        stack_size.assert_not_called()
        self.assertEqual(12, credential_proxy.ThreadCap.max_threads)


if __name__ == "__main__":
    unittest.main()
