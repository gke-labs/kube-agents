"""Unit tests for scope_publisher — the resolved scope the A2A gateway reads.

Run: cd agents/platform/scripts && python3 -m unittest discover -p 'test_scope_publisher.py'

The broker is faked by FakeBroker, which answers only the five argv shapes the broker's
`scope` role admits, token for token, and only for a project or number a shape-2 to shape-5
answer returned earlier in the run (the broker's member window). A command outside that
contract fails the test, so the publisher cannot ship a call the real broker refuses.
"""

import base64
import gzip
import hashlib
import io
import json
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cluster_agent_reconcile as rec  # noqa: E402
import scope_policy  # noqa: E402
import scope_publisher as pub  # noqa: E402

# The shared memberHash vector: lane 4 (the Go gateway) and the operator's ScopeResolved
# check pin the same input bytes and the same hash. A change here is a change to the
# contract, made on both sides at once.
MEMBER_HASH_VECTOR_INPUT = (
    '{"present":true,"projects":["team-b","team-a","team-a"],'
    '"folders":["222222222222","111111111111"],"organizations":[],'
    '"sharedVpcHosts":["host-project-1"],'
    '"exclude":{"projects":["legacy-*","123456789012"],'
    '"clusters":[{"projectId":"team-a","location":"us-central1","clusterName":"c1"}]}}'
)
MEMBER_HASH_VECTOR_CANONICAL = (
    '{"exclude":{"projects":["123456789012","legacy-*"]},'
    '"folders":["111111111111","222222222222"],"maxProjects":100,"metricsScopes":[],'
    '"organizations":[],"projects":["team-a","team-b"],"sharedVpcHosts":["host-project-1"]}'
)
MEMBER_HASH_VECTOR_HASH = "sha256:078c09284502aeccfafc4e819358684d7b3938b6f0e6b8204967114a3eaf8118"
# Two more vectors, written on the Go side; the Go tests of the operator and gateway changes
# pin all three.
MEMBER_HASH_GATEWAY_VECTORS = (
    ('{"present":true,"projects":["p2","p1","p1"],"folders":["123"],"organizations":[],'
     '"sharedVpcHosts":["host-a"],"metricsScopes":["scope-p"],"maxProjects":100,'
     '"exclude":{"projects":["team-*","legacy"],"clusters":[{"projectId":"p1","location":"us-east1","clusterName":"x"}]}}',
     "sha256:973c98df4c5a1430d79cb96f1bb482cb7326fc50bdbeb22a0b1a60d6f811062f"),
    ('{"present":true,"folders":["123"]}',
     "sha256:1fbf7a3528db2af0695f56e453d28d49c4244a7bad037954b85c7f7d69f60cfe"),
)

# The five argv shapes of the broker's `scope` role (the #4119 contract, section 5). "{}" is
# the one argument; every other token is fixed.
SHAPE_PROBE = ("gcloud", "container", "clusters", "list", "--project", "{}", "--format=value(name,location)")
SHAPE_ASSET_SEARCH = ("gcloud", "asset", "search-all-resources", "--scope={}",
                      "--asset-types=container.googleapis.com/Cluster", "--format=json(name,location)")
SHAPE_SHARED_VPC = ("gcloud", "compute", "shared-vpc", "list-associated-resources", "{}", "--format=json(id,type)")
SHAPE_METRICS_SCOPE = ("gcloud", "beta", "monitoring", "metrics-scopes", "describe",
                       "locations/global/metricsScopes/{}", "--format=json(name,monitoredProjects)")
SHAPE_PROJECT_NAME = ("gcloud", "projects", "describe", "{}", "--format=value(projectId)")
SHAPES = (SHAPE_PROBE, SHAPE_ASSET_SEARCH, SHAPE_SHARED_VPC, SHAPE_METRICS_SCOPE, SHAPE_PROJECT_NAME)

DENIED_STDERR = "ERROR: (gcloud.container.clusters.list) ResponseError: code=403, message=PERMISSION_DENIED"
API_DISABLED_STDERR = ("ERROR: (gcloud.container.clusters.list) Kubernetes Engine API has not been used in "
                       "project 1 before or it is disabled. SERVICE_DISABLED")


def _match_shape(argv) -> tuple[tuple, str] | None:
    """(shape, argument) when argv is exactly one contract shape, else None."""
    for shape in SHAPES:
        if len(argv) != len(shape):
            continue
        argument = None
        for token, template in zip(argv, shape):
            if "{}" in template:
                prefix, suffix = template.split("{}")
                if not (token.startswith(prefix) and token.endswith(suffix)) or len(token) <= len(prefix) + len(suffix):
                    break
                argument = token[len(prefix):len(token) - len(suffix)]
            elif token != template:
                break
        else:
            return shape, argument
    return None


class FakeBroker:
    """The broker's /v1/exec for the `scope` caller, as a COMMAND_RUNNER.

    `assets` maps a container (`folders/<n>`) to the project IDs whose clusters the asset
    search returns; `xpn` a Shared VPC host to its service projects; `scopes` a Metrics
    Scope to the project numbers it monitors; `names` a number to its project ID; `probes`
    a project to the stderr its `clusters list` fails with (absent: it lists one cluster).
    `fail` maps an argument to the stderr its shape-2/3/4/5 call fails with; `timeouts`
    holds the arguments whose call times out. `direct` holds the projects the broker admits
    to the probe without a lookup (the management project, and the declared `projects` no
    exclude entry matches): the management project unless a test says otherwise. Every call
    is recorded in `calls`. `warnings` maps a project to the stderr its `clusters list` warns
    with while still exiting 0, as gcloud does when some locations did not respond.
    """

    def __init__(self, assets=None, xpn=None, scopes=None, names=None, probes=None, fail=None, timeouts=(),
                 listings=None, direct=None, warnings=None):
        self.listings = listings or {}
        self.warnings = warnings or {}
        self.direct = set(direct) if direct is not None else {MANAGEMENT}
        self.assets, self.xpn, self.scopes = assets or {}, xpn or {}, scopes or {}
        self.names, self.probes, self.fail = names or {}, probes or {}, fail or {}
        self.timeouts = set(timeouts)
        self.window: set[str] = set()
        self.calls: list[list[str]] = []

    def __call__(self, argv, *, check, timeout):
        self.calls.append(list(argv))
        matched = _match_shape(argv)
        if matched is None:
            raise AssertionError(f"argv outside the scope role's five shapes: {argv}")
        shape, argument = matched
        if not self.admits(shape, argument):
            raise AssertionError(f"{argument} was not returned to the scope caller before {argv}")
        if argument in self.timeouts:
            raise subprocess.TimeoutExpired(argv, timeout)
        if argument in self.fail:
            return self._answer(argv, check, "", self.fail[argument], 1)
        if shape == SHAPE_PROBE:
            if argument in self.probes:
                return self._answer(argv, check, "", self.probes[argument], 1)
            return self._answer(argv, check, self.listings.get(argument, "prod us-central1\n"),
                                self.warnings.get(argument, ""), 0)
        if shape == SHAPE_ASSET_SEARCH:
            projects = self.assets.get(argument, [])
            self.window.update(projects)
            rows = [{"name": f"//container.googleapis.com/projects/{p}/locations/us-central1/clusters/prod",
                     "location": "us-central1"} for p in projects]
            return self._answer(argv, check, json.dumps(rows), "", 0)
        if shape == SHAPE_SHARED_VPC:
            projects = self.xpn.get(argument, [])
            self.window.update(projects)
            return self._answer(argv, check, json.dumps([{"id": p, "type": "PROJECT"} for p in projects]), "", 0)
        if shape == SHAPE_METRICS_SCOPE:
            numbers = self.scopes.get(argument, [])
            self.window.update(numbers)
            monitored = [{"name": f"locations/global/metricsScopes/{argument}/projects/{n}"} for n in numbers]
            return self._answer(argv, check, json.dumps({"name": argument, "monitoredProjects": monitored}), "", 0)
        project = self.names[argument]
        self.window.add(project)
        return self._answer(argv, check, project + "\n", "", 0)

    def admits(self, shape, argument):
        if shape == SHAPE_PROBE:
            return argument in self.window or argument in self.direct
        if shape == SHAPE_PROJECT_NAME:
            return argument in self.window
        return True

    @staticmethod
    def _answer(argv, check, stdout, stderr, code):
        if check and code:
            raise subprocess.CalledProcessError(code, argv, stdout, stderr)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class MemberHashTest(unittest.TestCase):
    def test_the_shared_vector(self):
        self.assertEqual(pub.member_hash(json.loads(MEMBER_HASH_VECTOR_INPUT)), MEMBER_HASH_VECTOR_HASH)
        # The canonical bytes the hash is taken over, for a Go implementation to compare.
        self.assertEqual(pub.MEMBER_HASH_PREFIX + __import__("hashlib").sha256(
            MEMBER_HASH_VECTOR_CANONICAL.encode()).hexdigest(), MEMBER_HASH_VECTOR_HASH)

    def test_the_gateway_vectors(self):
        for scope, want in MEMBER_HASH_GATEWAY_VECTORS:
            self.assertEqual(pub.member_hash(json.loads(scope)), want, scope)

    def test_exclude_clusters_and_order_do_not_change_the_hash(self):
        declared = json.loads(MEMBER_HASH_VECTOR_INPUT)
        declared["exclude"]["clusters"] = []
        declared["projects"] = ["team-a", "team-b"]
        declared["folders"].reverse()
        self.assertEqual(pub.member_hash(declared), MEMBER_HASH_VECTOR_HASH)

    def test_each_membership_field_changes_the_hash(self):
        base = json.loads(MEMBER_HASH_VECTOR_INPUT)
        edits = (
            ("projects", ["team-a"]),
            ("folders", ["111111111111"]),
            ("organizations", ["333333333333"]),
            ("sharedVpcHosts", []),
            ("metricsScopes", ["scope-project-1"]),
            ("exclude", {"projects": ["legacy-*"]}),
            ("maxProjects", 200),
        )
        for key, value in edits:
            declared = dict(base, **{key: value})
            self.assertNotEqual(pub.member_hash(declared), MEMBER_HASH_VECTOR_HASH, key)

    def test_a_missing_or_malformed_field_reads_as_its_default(self):
        self.assertEqual(pub.member_hash({}), pub.member_hash({"maxProjects": 100, "projects": "team-a",
                                                                "exclude": ["x"]}))


class BrokerRunTest(unittest.TestCase):
    ARGV = list(SHAPE_PROJECT_NAME[:3]) + ["123456789012", SHAPE_PROJECT_NAME[4]]

    def _run(self, completed, check=True):
        with mock.patch.object(pub.subprocess, "run", return_value=completed) as run, \
                mock.patch.dict(pub.os.environ, {"KUBECONFIG": "/tmp/kubeconfig"}), \
                mock.patch.object(pub, "log"):
            try:
                return pub.broker_run(self.ARGV, check=check, timeout=12), run
            except subprocess.CalledProcessError as e:
                return e, run

    def test_it_runs_the_client_with_the_argv_and_without_a_kubeconfig(self):
        result, run = self._run(subprocess.CompletedProcess([], 0, "team-a\n", ""))
        self.assertEqual(result.stdout, "team-a\n")
        args, kwargs = run.call_args
        self.assertEqual(args[0], [sys.executable, str(pub.BROKER_CLIENT_SCRIPT), *self.ARGV])
        self.assertEqual(kwargs["timeout"], 12)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertNotIn("KUBECONFIG", kwargs["env"])
        # The lookups' cap admits no shim retry; the client is told so, as the reconciler's own
        # sandbox hop tells it.
        self.assertEqual(str(rec.SHIM_RETRY_DEADLINE_SECONDS), kwargs["env"][pub.RETRY_DEADLINE_ENV])

    def test_a_failure_raises_with_the_broker_stderr_for_the_lookups_to_classify(self):
        error, _ = self._run(subprocess.CompletedProcess([], 1, "", DENIED_STDERR))
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertEqual(rec._classify_list_failure(error.stderr), rec.OUTCOME_DENIED)
        result, _ = self._run(subprocess.CompletedProcess([], 1, "", DENIED_STDERR), check=False)
        self.assertEqual(result.returncode, 1)

    def test_a_policy_refusal_reads_unreachable_whatever_its_text(self):
        refused = subprocess.CompletedProcess([], pub.EXIT_SECURITY_POLICY_BLOCKED, "",
                                              "403 Permission denied: is not enabled for this caller")
        error, _ = self._run(refused)
        self.assertEqual(error.stderr, pub.POLICY_REFUSED_STDERR)
        self.assertEqual(rec._classify_list_failure(error.stderr), rec.OUTCOME_UNREACHABLE)

    def test_a_timeout_propagates_for_the_lookup_to_read_unreachable(self):
        with mock.patch.object(pub.subprocess, "run", side_effect=subprocess.TimeoutExpired(self.ARGV, 12)):
            with self.assertRaises(subprocess.TimeoutExpired):
                pub.broker_run(self.ARGV, check=True, timeout=12)
            with mock.patch.object(rec, "COMMAND_RUNNER", pub.broker_run), mock.patch.object(rec, "log"):
                self.assertEqual(rec._project_id_of("123456789012"), (None, rec.OUTCOME_UNREACHABLE))


class FakeClock:
    """time.monotonic and time.sleep for broker_run's retry: sleeping is what moves it."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def patch(self):
        return mock.patch.multiple(pub.time, monotonic=self.monotonic, sleep=self.sleep)


SCOPE_ARGUMENT_STDERR = ("The scope caller may name only what scope.json declares, or a member an "
                         "earlier lookup returned within the last 5 hours.\npolicy rule: caller.scope-argument\n")
SCOPE_ARGV_STDERR = "The scope caller may run only the five lookups.\npolicy rule: caller.scope-argv\n"
UNREADABLE_DECLARATION_STDERR = ("The broker cannot read the scope declaration (FileNotFoundError); nothing is "
                                 "admitted.\npolicy rule: caller.scope-argument\n")


class ScopeArgumentRetryTest(unittest.TestCase):
    """A `caller.scope-argument` refusal is waited out while the broker's scope.json
    catches up, inside the lookup's own timeout; any other refusal is answered at once."""

    ARGV = [t.format("folders/1") for t in SHAPE_ASSET_SEARCH]

    def setUp(self):
        pub._scope_argument_wait.reset()
        self.addCleanup(pub._scope_argument_wait.reset)

    def _run(self, answers, timeout=120, check=True, argv=None):
        clock = FakeClock()
        calls = []

        def run(cmd, **kwargs):
            calls.append(kwargs["timeout"])
            return answers.pop(0)

        with mock.patch.object(pub.subprocess, "run", side_effect=run), clock.patch(), mock.patch.object(pub, "log"):
            try:
                result = pub.broker_run(argv or self.ARGV, check=check, timeout=timeout)
            except subprocess.CalledProcessError as e:
                result = e
        return result, calls, clock

    @staticmethod
    def _refused(stderr=SCOPE_ARGUMENT_STDERR):
        return subprocess.CompletedProcess([], pub.EXIT_SECURITY_POLICY_BLOCKED, "", stderr)

    def test_a_refusal_the_mount_catches_up_with_is_answered_in_the_same_call(self):
        answered = subprocess.CompletedProcess([], 0, "[]", "")
        result, calls, clock = self._run([self._refused(), self._refused(), answered])
        self.assertEqual((0, "[]"), (result.returncode, result.stdout))
        self.assertEqual(3, len(calls))
        self.assertEqual([pub.SCOPE_ARGUMENT_RETRY_SECONDS] * 2, clock.slept)
        self.assertTrue(pub._scope_argument_wait.caught_up)

    def test_a_broker_that_cannot_read_its_scope_json_is_not_waited_for(self):
        # The same rule, but waiting does not end it: answered at once, as before.
        error, calls, clock = self._run([self._refused(UNREADABLE_DECLARATION_STDERR) for _ in range(5)])
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertEqual((1, []), (len(calls), clock.slept))

    def test_the_undeclared_message_is_the_one_the_broker_sends(self):
        # Pinned to scope_policy's own refusal, so a reworded message reds here.
        import scope_policy
        with tempfile.TemporaryDirectory() as tmp:
            scope_file = Path(tmp) / "scope.json"
            scope_file.write_text(json.dumps({"present": True, "folders": ["222"]}))
            refusal, _ = scope_policy.check(self.ARGV, extras=False, scope_file=str(scope_file),
                                            window=scope_policy.MemberWindow())
        self.assertEqual(scope_policy.RULE_SCOPE_ARGUMENT, refusal.rule)
        self.assertTrue(refusal.message.startswith(pub.SCOPE_ARGUMENT_UNDECLARED_PREFIX), refusal.message)

    def test_a_timeout_after_a_wait_counts_as_a_catch_up(self):
        # The broker may have admitted the attempt that ran out of time.
        clock = FakeClock()
        answers = [self._refused(), subprocess.TimeoutExpired(self.ARGV, 5)]

        def run(cmd, **kwargs):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(pub.subprocess, "run", side_effect=run), clock.patch(), mock.patch.object(pub, "log"):
            with self.assertRaises(subprocess.TimeoutExpired):
                pub.broker_run(self.ARGV, check=True, timeout=120)
        self.assertTrue(pub._scope_argument_wait.caught_up)

    def test_another_failure_after_a_wait_also_counts_as_a_catch_up(self):
        # Conservative: a client failure may hide an admitted answer; resolving again
        # costs time, never an admit.
        unavailable = subprocess.CompletedProcess([], 1, "", "credential proxy unavailable: timed out\n")
        error, _, _ = self._run([self._refused(), unavailable])
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertTrue(pub._scope_argument_wait.caught_up)

    def test_a_refused_probe_is_not_waited_for(self):
        # The same rule on a probe means the member window does not hold the project;
        # waiting does not change that.
        probe = [t.format("team-project") for t in SHAPE_PROBE]
        error, calls, clock = self._run([self._refused() for _ in range(5)], argv=probe)
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertEqual((1, []), (len(calls), clock.slept))
        self.assertFalse(pub._scope_argument_wait.caught_up)
        # It tells the run that the window lost a member, for one recovery pass.
        self.assertTrue(pub._scope_argument_wait.probe_refused)

    def test_a_refused_project_number_lookup_is_taken_for_a_lost_member(self):
        lookup = [t.format("111") for t in SHAPE_PROJECT_NAME]
        self._run([self._refused()], argv=lookup)
        self.assertTrue(pub._scope_argument_wait.probe_refused)
        self.assertEqual({"111"}, pub._scope_argument_wait.refused)

    def test_a_refused_probe_is_recorded_until_a_later_probe_of_it_answers(self):
        probe = [t.format("team-project") for t in SHAPE_PROBE]
        self._run([self._refused()], argv=probe)
        self.assertEqual({"team-project"}, pub._scope_argument_wait.refused)
        with mock.patch.object(pub.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 12)), \
                self.assertRaises(subprocess.TimeoutExpired):
            pub.broker_run(probe, check=True, timeout=12)
        self.assertEqual(set(), pub._scope_argument_wait.refused)

    def test_a_refused_source_lookup_is_not_taken_for_a_refused_probe(self):
        answered = subprocess.CompletedProcess([], 0, "[]", "")
        self._run([self._refused(), answered])
        self.assertFalse(pub._scope_argument_wait.probe_refused)
        self.assertEqual(set(), pub._scope_argument_wait.refused)

    def test_another_refusal_of_a_probe_is_not_taken_for_a_lost_member(self):
        probe = [t.format("team-project") for t in SHAPE_PROBE]
        for stderr in (SCOPE_ARGV_STDERR, UNREADABLE_DECLARATION_STDERR):
            pub._scope_argument_wait.reset()
            self._run([self._refused(stderr)], argv=probe)
            self.assertFalse(pub._scope_argument_wait.probe_refused, stderr)
            self.assertEqual(set(), pub._scope_argument_wait.refused, stderr)

    def test_the_window_is_the_runs_not_each_lookups(self):
        clock = FakeClock()
        answers = [self._refused() for _ in range(200)]
        with mock.patch.object(pub.subprocess, "run", side_effect=lambda cmd, **kw: answers.pop(0)), clock.patch(), \
                mock.patch.object(pub, "log"):
            for container in ("folders/1", "folders/2", "folders/3"):
                with self.assertRaises(subprocess.CalledProcessError):
                    pub.broker_run([t.format(container) for t in SHAPE_ASSET_SEARCH], check=True, timeout=1000)
        self.assertLessEqual(sum(clock.slept), pub.SCOPE_ARGUMENT_RETRY_WINDOW_SECONDS)

    def test_the_last_attempt_still_gets_time_to_run(self):
        _, calls, _ = self._run([self._refused() for _ in range(100)], timeout=114.3)
        self.assertGreaterEqual(min(calls), pub.SCOPE_ARGUMENT_MIN_ATTEMPT_SECONDS)

    def test_another_refusal_is_not_retried(self):
        error, calls, clock = self._run([self._refused(SCOPE_ARGV_STDERR)])
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertEqual(pub.POLICY_REFUSED_STDERR, error.stderr)
        self.assertEqual((1, []), (len(calls), clock.slept))

    def test_the_retry_never_runs_past_the_lookups_timeout(self):
        # 12 s: one wait of 5 leaves the next attempt 7, more than the minimum; a second
        # would leave 2, less than it. Each call gets what is left.
        error, calls, clock = self._run([self._refused() for _ in range(10)], timeout=12)
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertEqual([12, 7], calls)
        self.assertLessEqual(sum(clock.slept), 12)
        self.assertEqual(pub.POLICY_REFUSED_STDERR, error.stderr)

    def test_a_refusal_that_never_ends_stops_at_the_retry_window(self):
        answers = [self._refused() for _ in range(100)]
        error, calls, clock = self._run(answers, timeout=1000)
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertLessEqual(sum(clock.slept), pub.SCOPE_ARGUMENT_RETRY_WINDOW_SECONDS)
        self.assertEqual(len(calls) - 1, len(clock.slept))


class FakeBrokerThroughClient:
    """The FakeBroker behind broker_run, as the real broker answers the scope caller.

    A source argument in `refusals` is refused with `caller.scope-argument` that many
    times, while the broker's scope.json does not name it yet; the first answer after that
    is its scope.json changing, which empties the member window as a new digest does. A
    probe or a project-number lookup of an argument outside the window gets the same rule.

    `flip_on(argv)` changes the broker's scope.json, once, before the first call it is true
    for: the window empties and every refusal left ends, with no source refused for it (an
    edit that adds no source, or a mount that catches up after its lookup gave up). `script`
    maps a source argument to the answers its calls get in turn, before the usual ones:
    "answer" (the usual answer), "refuse", "fail" (a client failure that reaches no policy
    check), "timeout", or "flip" (the mount catches up: the window empties, and the call is
    answered).
    """

    def __init__(self, broker, refusals, flip_on=None, script=None):
        self.broker, self.refusals = broker, dict(refusals)
        self.flip_on, self.flipped = flip_on, False
        self.script = {argument: list(answers) for argument, answers in (script or {}).items()}

    def _flip(self):
        self.broker.window.clear()
        self.refusals = {argument: None for argument in self.refusals}

    def _refused(self, cmd):
        return subprocess.CompletedProcess(cmd, pub.EXIT_SECURITY_POLICY_BLOCKED, "", SCOPE_ARGUMENT_STDERR)

    def __call__(self, cmd, **kwargs):
        argv = cmd[2:]
        if self.flip_on is not None and not self.flipped and self.flip_on(argv):
            self.flipped = True
            self._flip()
        for argument, answers in self.script.items():
            if answers and any(argument in token for token in argv):
                action = answers.pop(0)
                if action == "answer":
                    break
                if action == "timeout":
                    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
                if action == "refuse":
                    return self._refused(cmd)
                if action == "fail":
                    return subprocess.CompletedProcess(cmd, 1, "", "credential proxy unavailable: connection reset")
                self.broker.window.clear()  # "flip"
        for argument, left in self.refusals.items():
            if left is not None and any(argument in token for token in argv):
                if left:
                    self.refusals[argument] = left - 1
                    return self._refused(cmd)
                self.refusals[argument] = None  # the mount caught up: a new digest
                self.broker.window.clear()
        matched = _match_shape(argv)
        if matched and not self.broker.admits(*matched):
            return self._refused(cmd)
        answer = self.broker(argv, check=False, timeout=kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, answer.returncode, answer.stdout, answer.stderr)


class FakeBrokerTest(unittest.TestCase):
    def test_it_refuses_anything_outside_the_five_shapes(self):
        broker = FakeBroker(assets={"folders/1": ["team-a"]})
        refused = (
            ["gcloud", "asset", "search-all-resources", "--scope=folders/1",
             "--asset-types=container.googleapis.com/Cluster", "--format=json(name,location)", "--log-http"],
            ["gcloud", "container", "clusters", "list", "--project=team-a", "--format=value(name,location)"],
            ["gcloud", "config", "get-value", "project"],
            ["kubectl", "get", "pods"],
        )
        for argv in refused:
            with self.assertRaises(AssertionError, msg=argv):
                broker(argv, check=True, timeout=1)

    def test_it_admits_a_probe_only_for_a_member_it_returned(self):
        broker = FakeBroker(assets={"folders/1": ["team-a"]})
        probe = [t.format("team-a") for t in SHAPE_PROBE]
        with self.assertRaises(AssertionError):
            broker(probe, check=True, timeout=1)
        broker([t.format("folders/1") for t in SHAPE_ASSET_SEARCH], check=True, timeout=1)
        self.assertEqual(broker(probe, check=True, timeout=1).returncode, 0)


class DocumentTest(unittest.TestCase):
    def _document(self, rows):
        return {"v": 1, "resolvedAt": "2026-11-02T14:15:03Z", "memberHash": MEMBER_HASH_VECTOR_HASH,
                "state": pub.STATE_OK, "excludedProjects": ["legacy-app"], "projects": rows}

    def test_it_is_compact_and_keeps_the_field_order(self):
        row = {"id": "payments-prod", "via": ["folders/123"], "outcome": "ok", "confirmedAt": "2026-11-02T14:15:01Z"}
        self.assertEqual(
            pub.encode_document(self._document([row])),
            '{"v":1,"resolvedAt":"2026-11-02T14:15:03Z","memberHash":"' + MEMBER_HASH_VECTOR_HASH + '",'
            '"state":"ok","excludedProjects":["legacy-app"],"projects":[{"id":"payments-prod",'
            '"via":["folders/123"],"outcome":"ok","confirmedAt":"2026-11-02T14:15:01Z"}]}')

    def test_past_the_byte_budget_it_publishes_too_large_with_no_rows(self):
        # maxProjects at the CRD maximum, with IDs at the CRD's 30-character maximum, each
        # under two sources: inside the budget.
        two_sources = ["folders/111111111111", "organizations/222222222222"]
        rows = [{"id": f"p{i:029d}", "via": two_sources, "outcome": "ok",
                 "confirmedAt": "2026-11-02T14:15:01Z"} for i in range(5000)]
        text = pub.encode_document(self._document(rows))
        self.assertEqual(json.loads(text)["state"], pub.STATE_OK)
        # Each under all four source kinds: past it.
        for row in rows:
            row["via"] = two_sources + ["sharedVpcHosts/host-project-0000000000000000",
                                        "metricsScopes/scope-project-000000000000000"]
        with mock.patch.object(pub, "log"):
            too_large = json.loads(pub.encode_document(self._document(rows)))
        self.assertEqual(too_large, {"v": 1, "resolvedAt": "2026-11-02T14:15:03Z",
                                     "memberHash": MEMBER_HASH_VECTOR_HASH, "state": pub.STATE_TOO_LARGE,
                                     "excludedProjects": [], "projects": []})

    def test_a_previous_document_keeps_only_well_formed_fields(self):
        raw = json.dumps({"v": 1, "resolvedAt": "t", "state": "ok", "excludedProjects": "legacy-1",
                          "numbers": {"111": "mon-proj-a", "222": 5},
                          "projects": [{"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "extra": 1},
                                       {"id": "team-x", "via": [FOLDER_A]},
                                       {"id": "team-y", "via": FOLDER_A, "outcome": "ok"}],
                          "carried": [{"id": "999", "via": ["metricsScopes/s"], "outcome": "denied", "number": "999"},
                                      {"id": 5, "via": [], "outcome": "ok"}]})
        self.assertEqual(pub.parse_document(raw), {
            "v": 1, "resolvedAt": "t", "state": "ok", "excludedProjects": [],
            "projects": [{"id": "team-a", "via": [FOLDER_A], "outcome": "ok"}],
            "carried": [{"id": "999", "via": ["metricsScopes/s"], "outcome": "denied", "number": "999"}],
            "numbers": {"111": "mon-proj-a"}})

    def test_a_previous_document_this_run_cannot_use_reads_as_none(self):
        good = json.dumps(self._document([]))
        self.assertEqual(pub.parse_document(good)["state"], pub.STATE_OK)
        for raw in (None, "", "not json", "[]", json.dumps(dict(self._document([]), v=2)),
                    json.dumps(dict(self._document([]), projects=None))):
            self.assertIsNone(pub.parse_document(raw), raw)


class KubeApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token = Path(tmp.name) / "token"
        token.write_text("kube-token\n")
        patches = (
            mock.patch.object(pub, "KUBE_TOKEN_FILE", token),
            mock.patch.object(pub, "KUBE_CA_FILE", Path(tmp.name) / "ca.crt"),
            mock.patch.object(pub.ssl, "create_default_context", return_value=None),
            mock.patch.dict(pub.os.environ, {"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"}),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.requests = []

    def _urlopen(self, *answers):
        answers = list(answers)

        def fake(request, timeout):
            self.requests.append(request)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return FakeResponse(json.dumps(answer).encode())
        return mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=fake)

    def test_it_reads_the_previous_document_and_its_resource_version(self):
        doc = {"v": 1, "resolvedAt": "t", "memberHash": "h", "state": "ok", "excludedProjects": [], "projects": []}
        with self._urlopen({"metadata": {"resourceVersion": "42"}, "data": {pub.DATA_KEY: json.dumps(doc)}}):
            self.assertEqual(pub.read_previous("kube-agents", "pa-resolved-scope"), (doc, "42", None))
        request = self.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, "https://10.0.0.1:443/api/v1/namespaces/kube-agents/configmaps/pa-resolved-scope")
        self.assertEqual(request.get_header("Authorization"), "Bearer kube-token")

    def test_an_empty_configmap_has_no_previous_document(self):
        with self._urlopen({"metadata": {"resourceVersion": "7"}}):
            self.assertEqual(pub.read_previous("kube-agents", "pa-resolved-scope"), (None, "7", None))

    def test_it_merge_patches_the_data_key_at_the_version_it_read(self):
        with self._urlopen({}):
            pub.write_document("kube-agents", "pa-resolved-scope", '{"v":1}', "42")
        request = self.requests[0]
        self.assertEqual(request.get_method(), "PATCH")
        self.assertEqual(request.get_header("Content-type"), "application/merge-patch+json")
        self.assertEqual(json.loads(request.data), {"data": {pub.DATA_KEY: '{"v":1}'},
                                                    "metadata": {"resourceVersion": "42"}})

    def test_a_conflict_is_raised(self):
        conflict = urllib.error.HTTPError("u", 409, "Conflict", {}, None)
        self.addCleanup(conflict.close)
        with self._urlopen(conflict), self.assertRaises(urllib.error.HTTPError):
            pub.write_document("kube-agents", "pa-resolved-scope", "{}", "42")

    def test_the_listing_is_read_from_binary_data_through_its_pointer(self):
        clusters = {"team-a": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]]}}
        data = pub.encode_listing(clusters)
        ref = {"name": "pa-scope-clusters", "resolvedAt": "t", "sha256": hashlib.sha256(data).hexdigest()}
        answer = {"binaryData": {pub.CLUSTERS_DATA_KEY: base64.b64encode(data).decode()}}
        with self._urlopen(answer):
            self.assertEqual(pub.read_listing("kube-agents", "pa-scope-clusters", ref), clusters)
        missing = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        self.addCleanup(missing.close)
        forbidden = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        self.addCleanup(forbidden.close)
        for refusal in (missing, forbidden, {"binaryData": {pub.CLUSTERS_DATA_KEY: "not base64!"}}, {}):
            with self._urlopen(refusal):
                self.assertIsNone(pub.read_listing("kube-agents", "pa-scope-clusters", ref))

    def test_the_previous_pointer_must_name_the_listing_object_and_the_run(self):
        ref = {"name": "pa-scope-clusters", "resolvedAt": PREVIOUS_TIME, "sha256": "x"}
        for doc_ref, want in ((ref, ref), ({**ref, "name": "somebody-else"}, None),
                              ({**ref, "resolvedAt": "2026-01-01T00:00:00Z"}, None), ("not a dict", None)):
            answer = {"data": {pub.DATA_KEY: json.dumps({"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [],
                                                         pub.DOC_CLUSTERS_REF: doc_ref})}}
            self.requests.clear()
            with self._urlopen(answer):
                _, _, got = pub.read_previous("kube-agents", "pa-resolved-scope", "pa-scope-clusters")
            self.assertEqual(got, want, doc_ref)
            self.assertEqual(len(self.requests), 1, "one read gives the document and its pointer (#10686 review)")

    def test_the_listing_write_merge_patches_its_one_binary_key(self):
        with self._urlopen({}):
            pub.write_listing("kube-agents", "pa-scope-clusters", b"\x1f\x8b-gzip")
        request = self.requests[0]
        self.assertEqual(request.get_method(), "PATCH")
        self.assertTrue(request.full_url.endswith("/configmaps/pa-scope-clusters"))
        self.assertEqual(json.loads(request.data), {"binaryData": {pub.CLUSTERS_DATA_KEY: base64.b64encode(b"\x1f\x8b-gzip").decode()}})

    def test_an_ipv6_service_host_is_bracketed(self):
        with mock.patch.dict(pub.os.environ, {"KUBERNETES_SERVICE_HOST": "fd00::1"}), self._urlopen({}):
            pub.read_previous("ns", "cm")
        self.assertTrue(self.requests[0].full_url.startswith("https://[fd00::1]:443/"))


MANAGEMENT = "mgmt-project"
# A listing budget short enough that a hanging lookup outlives it, and the bound past which
# the run is held by that lookup rather than by the budget (only a regression reaches it).
SHORT_BUDGET_SECONDS = 0.2
SYNC_FAILURE_TIMEOUT_SECONDS = 10.0
# Long enough that two commands run in parallel would overlap.
OVERLAP_WINDOW_SECONDS = 0.02
FOLDER_A = "folders/111111111111"
FOLDER_B = "folders/222222222222"
ORG = "organizations/333333333333"
PREVIOUS_TIME = "2026-11-02T14:00:00Z"
# The time a test gives two builds it compares, later than PREVIOUS_TIME.
BUILD_TIME = "2026-11-03T09:00:00Z"


def _scope(**fields):
    return dict({"present": True}, **fields)


class BuildDocumentTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(rec, "log"), mock.patch.object(pub, "log")):
            p.start()
            self.addCleanup(p.stop)

    def _build(self, broker, declared, previous=None):
        # The broker admits what scope_policy admits directly: the management project, and the
        # declared projects no exclude entry matches.
        patterns = (declared.get("exclude") or {}).get("projects") or []
        broker.direct |= {p for p in declared.get("projects") or [] if not scope_policy._excluded_by(p, patterns)}
        with mock.patch.object(rec, "COMMAND_RUNNER", broker):
            document = pub.build_document(declared, MANAGEMENT, previous)
        for argv in broker.calls:
            if argv[:4] != list(SHAPE_PROBE[:4]):
                self.assertNotIn(MANAGEMENT, " ".join(argv), "the management project is named only to the probe")
        return document

    @staticmethod
    def _rows(document):
        return {row["id"]: row for row in document["projects"]}

    @staticmethod
    def _probed(broker):
        """The member probes: every `clusters list` but the ones the broker admits directly."""
        return sorted(argv[5] for argv in broker.calls
                      if argv[:4] == list(SHAPE_PROBE[:4]) and argv[5] not in broker.direct)

    @staticmethod
    def _listed_directly(broker):
        """The `clusters list` calls for the management project and the declared projects."""
        return sorted(argv[5] for argv in broker.calls
                      if argv[:4] == list(SHAPE_PROBE[:4]) and argv[5] in broker.direct)

    def test_container_members_are_probed_and_confirmed(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a", "team-b"], ORG: ["team-b", "team-c"]})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]], organizations=[ORG.split("/")[1]]))
        self.assertEqual(document["state"], pub.STATE_OK)
        self.assertEqual(document["memberHash"], pub.member_hash(_scope(folders=[FOLDER_A.split("/")[1]],
                                                                        organizations=[ORG.split("/")[1]])))
        self.assertEqual(document["projects"], [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": document["resolvedAt"]},
            {"id": "team-b", "via": [FOLDER_A, ORG], "outcome": "ok", "confirmedAt": document["resolvedAt"]},
            {"id": "team-c", "via": [ORG], "outcome": "ok", "confirmedAt": document["resolvedAt"]},
        ])
        self.assertEqual(self._probed(broker), ["team-a", "team-b", "team-c"])

    def test_explicit_and_management_projects_get_no_row_and_are_listed_only_for_the_map(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a", "explicit-1", MANAGEMENT]})
        document = self._build(broker, _scope(projects=["explicit-1"], folders=[FOLDER_A.split("/")[1]]))
        self.assertEqual(list(self._rows(document)), ["team-a"])
        self.assertEqual(self._probed(broker), ["team-a"])
        self.assertEqual(self._listed_directly(broker), ["explicit-1", MANAGEMENT])
        # Listed after every member probe: they decide no row.
        probes = [argv[5] for argv in broker.calls if argv[:4] == list(SHAPE_PROBE[:4])]
        self.assertEqual(probes[-2:], ["explicit-1", MANAGEMENT])

    def test_selector_members_by_id_and_by_number(self):
        broker = FakeBroker(xpn={"host-project": ["svc-proj-a"]},
                            scopes={"scope-project": ["111", "222"]},
                            names={"111": "mon-proj-a", "222": "mon-proj-b"})
        document = self._build(broker, _scope(sharedVpcHosts=["host-project"], metricsScopes=["scope-project"]))
        self.assertEqual(self._rows(document), {
            "mon-proj-a": {"id": "mon-proj-a", "via": ["metricsScopes/scope-project"], "outcome": "ok",
                      "confirmedAt": document["resolvedAt"]},
            "mon-proj-b": {"id": "mon-proj-b", "via": ["metricsScopes/scope-project"], "outcome": "ok",
                      "confirmedAt": document["resolvedAt"]},
            "svc-proj-a": {"id": "svc-proj-a", "via": ["sharedVpcHosts/host-project"], "outcome": "ok",
                      "confirmedAt": document["resolvedAt"]},
        })

    def test_a_number_that_cannot_be_named_gets_no_row(self):
        broker = FakeBroker(scopes={"scope-project": ["111"]}, fail={"111": "ERROR: PERMISSION_DENIED"})
        document = self._build(broker, _scope(metricsScopes=["scope-project"]))
        self.assertEqual(document["projects"], [])
        self.assertEqual(self._probed(broker), [])

    def test_exclusions_by_glob_and_by_number_are_recorded(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a", "legacy-1", MANAGEMENT]},
                            scopes={"scope-project": ["111", "222"]}, names={"111": "mon-proj-a", "222": "mon-proj-b"})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]], metricsScopes=["scope-project"],
                                              exclude={"projects": ["legacy-*", "222", "mgmt-*"]}))
        self.assertEqual(list(self._rows(document)), ["mon-proj-a", "team-a"])
        # The entry that matches the management project is not applied, so it is not listed.
        self.assertEqual(document["excludedProjects"], ["legacy-1", "mon-proj-b"])
        self.assertNotIn("legacy-1", self._probed(broker))

    def test_probe_outcomes(self):
        broker = FakeBroker(assets={FOLDER_A: ["p-ok", "p-denied", "p-off", "p-slow", "p-refused"]},
                            probes={"p-denied": DENIED_STDERR, "p-off": API_DISABLED_STDERR,
                                    "p-refused": pub.POLICY_REFUSED_STDERR},
                            timeouts={"p-slow"})
        rows = self._rows(self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]])))
        self.assertEqual({p: r["outcome"] for p, r in rows.items()},
                         {"p-ok": "ok", "p-denied": "denied", "p-off": "api-disabled",
                          "p-slow": "unreachable", "p-refused": "unreachable"})
        self.assertEqual([p for p, r in rows.items() if "confirmedAt" in r], ["p-ok"])

    def test_the_cap_counts_management_and_explicit_first_and_skips_a_whole_container(self):
        # maxProjects 4: the management project and one explicit project take two slots; the
        # first folder's three members would cross the cap, so it is left out whole; the
        # second folder's two fit.
        broker = FakeBroker(assets={FOLDER_A: ["a-1", "a-2", "a-3"], FOLDER_B: ["b-1", "b-2"]})
        document = self._build(broker, _scope(maxProjects=4, projects=["explicit-1"],
                                              folders=[FOLDER_A.split("/")[1], FOLDER_B.split("/")[1]]))
        self.assertEqual(list(self._rows(document)), ["b-1", "b-2"])
        self.assertEqual(self._probed(broker), ["b-1", "b-2"])

    def test_a_failed_source_carries_its_members_forward_unprobed(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME},
            {"id": "team-x", "via": [FOLDER_A], "outcome": "denied"},
        ]}
        broker = FakeBroker(fail={FOLDER_A: "connection reset by peer"})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]), previous)
        self.assertEqual(document["projects"], [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME},
            {"id": "team-x", "via": [FOLDER_A], "outcome": "denied"},
        ])
        self.assertEqual(self._probed(broker), [])

    def test_a_carried_member_a_new_entry_excludes_is_recorded_as_excluded(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "legacy-1", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME},
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(fail={FOLDER_A: "connection reset by peer"})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]],
                                              exclude={"projects": ["legacy-*"]}), previous)
        self.assertEqual(list(self._rows(document)), ["team-a"])
        self.assertEqual(document["excludedProjects"], ["legacy-1"])

    # A number entry in exclude.projects keeps excluding the project it was named to, on every
    # route that reaches the project by ID, after the run that named it.
    NUMBER_ENTRY_SCOPE = {"folders": ["111111111111"], "metricsScopes": ["scope-project"],
                          "exclude": {"projects": ["123456789012"]}}

    def _named_once(self):
        broker = FakeBroker(assets={FOLDER_A: ["foo-project"]}, scopes={"scope-project": ["123456789012"]},
                            names={"123456789012": "foo-project"})
        document = self._build(broker, _scope(**self.NUMBER_ENTRY_SCOPE))
        self.assertEqual((document["projects"], document["excludedProjects"]), ([], ["foo-project"]))
        self.assertEqual(document["numbers"], {"123456789012": "foo-project"})
        return document

    def test_a_number_entry_still_excludes_when_the_naming_call_fails(self):
        previous = self._named_once()
        broker = FakeBroker(assets={FOLDER_A: ["foo-project"]}, scopes={"scope-project": ["123456789012"]},
                            fail={"123456789012": "ERROR: 503 backend unavailable"})
        document = self._build(broker, _scope(**self.NUMBER_ENTRY_SCOPE), previous)
        self.assertEqual((document["projects"], document["excludedProjects"]), ([], ["foo-project"]))
        self.assertNotIn("foo-project", self._probed(broker))

    def test_a_number_entry_still_excludes_when_the_metrics_scope_is_removed(self):
        previous = self._named_once()
        broker = FakeBroker(assets={FOLDER_A: ["foo-project"]})
        declared = _scope(folders=["111111111111"], exclude={"projects": ["123456789012"]})
        for _ in range(2):  # and on the run after, from this run's memo
            previous = self._build(broker, declared, previous)
            self.assertEqual((previous["projects"], previous["excludedProjects"]), ([], ["foo-project"]))

    def test_a_number_entry_added_while_the_metrics_scope_is_down_drops_the_carried_row(self):
        broker = FakeBroker(assets={FOLDER_A: []}, scopes={"scope-project": ["123456789012"]},
                            names={"123456789012": "foo-project"})
        previous = self._build(broker, _scope(metricsScopes=["scope-project"]))
        self.assertEqual([row["id"] for row in previous["projects"]], ["foo-project"])
        broker = FakeBroker(fail={"scope-project": "connection reset by peer"})
        document = self._build(broker, _scope(metricsScopes=["scope-project"],
                                              exclude={"projects": ["123456789012"]}), previous)
        self.assertEqual((document["projects"], document["excludedProjects"]), ([], ["foo-project"]))

    def test_a_number_entry_added_after_the_metrics_scope_stops_reporting_still_excludes(self):
        # The pair outlives the Metrics Scope's report while the project stays in the set
        # through the folder, as the reconcile's row keeps the number.
        broker = FakeBroker(assets={FOLDER_A: ["foo-project"]}, scopes={"scope-project": []})
        for declared in (_scope(folders=["111111111111"], metricsScopes=["scope-project"]),
                         _scope(folders=["111111111111"])):
            # Run 1 named it while not excluded, so it has a row via both sources.
            first = self._build(FakeBroker(assets={FOLDER_A: ["foo-project"]}, scopes={"scope-project": ["123456789012"]},
                                           names={"123456789012": "foo-project"}),
                                _scope(folders=["111111111111"], metricsScopes=["scope-project"]))
            second = self._build(broker, declared, first)
            self.assertEqual(second["numbers"], {"123456789012": "foo-project"})
            third = self._build(FakeBroker(assets={FOLDER_A: ["foo-project"]}, scopes={"scope-project": []}),
                                dict(declared, exclude={"projects": ["123456789012"]}), second)
            self.assertEqual((third["projects"], third["excludedProjects"]), ([], ["foo-project"]), declared)

    def test_a_malformed_previous_carry_does_not_stop_the_run(self):
        for previous in ({"v": 1, "resolvedAt": PREVIOUS_TIME, "projects": [], "carried": 5},
                         {"v": 1, "resolvedAt": PREVIOUS_TIME, "projects": [],
                          "carried": [{"id": 5, "via": [FOLDER_A]}, {"id": ["a"], "via": [FOLDER_A]},
                                      {"id": "x-project", "via": FOLDER_A}],
                          "numbers": ["not", "a", "dict"]}):
            broker = FakeBroker(fail={FOLDER_A: "connection reset by peer"}, assets={FOLDER_B: ["team-b"]})
            document = self._build(broker, _scope(folders=["111111111111", "222222222222"]), previous)
            self.assertEqual(list(self._rows(document)), ["team-b"])

    def test_a_failed_source_counts_its_carried_unnamed_member_against_the_cap(self):
        # maxProjects 3: the management project, then a monitored project no run could name
        # (carried, no row), then a folder of two, which would cross the cap. The next run, with
        # the Metrics Scope down, still counts the unnamed member and keeps the folder out.
        declared = _scope(maxProjects=3, folders=["111111111111"], metricsScopes=["scope-project"])
        broker = FakeBroker(assets={FOLDER_A: ["fa-project", "fb-project"]}, scopes={"scope-project": ["999"]},
                            fail={"999": "ERROR: PERMISSION_DENIED"})
        previous = self._build(broker, declared)
        self.assertEqual(previous["projects"], [])
        self.assertEqual(previous["carried"], [{"id": "999", "via": ["metricsScopes/scope-project"],
                                                "outcome": "denied", "number": "999"}])
        broker = FakeBroker(assets={FOLDER_A: ["fa-project", "fb-project"]},
                            fail={"scope-project": "connection reset by peer"})
        document = self._build(broker, declared, previous)
        self.assertEqual(document["projects"], [])
        self.assertEqual(self._probed(broker), [])

    def test_a_member_also_declared_explicitly_is_carried_not_a_row(self):
        broker = FakeBroker(assets={FOLDER_A: ["explicit-1", "team-a"]})
        document = self._build(broker, _scope(projects=["explicit-1"], folders=["111111111111"]))
        self.assertEqual(list(self._rows(document)), ["team-a"])
        self.assertEqual(document["carried"], [{"id": "explicit-1", "via": ["explicit", FOLDER_A], "outcome": "ok"}])

    def test_when_every_source_fails_the_previous_resolved_at_is_kept(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(fail={FOLDER_A: "caller could not be authenticated",
                                  "host-project": "caller could not be authenticated"})
        document = self._build(broker, _scope(folders=["111111111111"], sharedVpcHosts=["host-project"]), previous)
        self.assertEqual((document["state"], document["resolvedAt"]), (pub.STATE_OK, PREVIOUS_TIME))
        self.assertEqual(document["projects"], previous["projects"])

    def test_when_every_source_fails_with_no_earlier_run_it_publishes_error(self):
        broker = FakeBroker(fail={FOLDER_A: "caller could not be authenticated"})
        declared = _scope(folders=["111111111111"])
        document = self._build(broker, declared)
        self.assertEqual((document["state"], document["projects"], document["memberHash"]),
                         (pub.STATE_ERROR, [], pub.member_hash(declared)))

    def test_every_source_failing_after_an_error_or_too_large_document_stays_error(self):
        broker = FakeBroker(fail={FOLDER_A: "caller could not be authenticated"})
        declared = _scope(folders=["111111111111"])
        first = self._build(broker, declared)
        self.assertEqual(first["state"], pub.STATE_ERROR)
        too_large = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "too-large", "excludedProjects": [], "projects": []}
        for previous in (first, too_large):
            document = self._build(FakeBroker(fail={FOLDER_A: "caller could not be authenticated"}), declared, previous)
            self.assertEqual(document["state"], pub.STATE_ERROR, previous["state"])

    def test_a_number_the_metrics_scope_lists_but_cannot_name_takes_the_naming_outcome(self):
        # The source answered, so this is not a carried row: the naming call's outcome is the
        # row's, as in the reconcile, and confirmedAt does not advance.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "numbers": {"111": "mon-proj-a"},
                    "projects": [{"id": "mon-proj-a", "via": ["metricsScopes/scope-project"], "outcome": "ok",
                                  "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(scopes={"scope-project": ["111"]}, fail={"111": "ERROR: PERMISSION_DENIED"})
        document = self._build(broker, _scope(metricsScopes=["scope-project"]), previous)
        self.assertEqual(document["projects"], [{"id": "mon-proj-a", "via": ["metricsScopes/scope-project"],
                                                 "outcome": "denied", "confirmedAt": PREVIOUS_TIME}])
        self.assertEqual(self._probed(broker), [])

    def test_a_number_a_failed_folder_carries_takes_the_naming_outcome_when_the_metrics_scope_answers(self):
        # Carried only when every source in its via failed: here the Metrics Scope answered.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "numbers": {"111": "mon-proj-a"},
                    "projects": [{"id": "mon-proj-a", "via": [FOLDER_A, "metricsScopes/scope-project"],
                                  "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(scopes={"scope-project": ["111"]},
                            fail={"111": "ERROR: PERMISSION_DENIED", FOLDER_A: "connection reset by peer"})
        document = self._build(broker, _scope(folders=["111111111111"], metricsScopes=["scope-project"]), previous)
        self.assertEqual(document["projects"], [{"id": "mon-proj-a", "via": [FOLDER_A, "metricsScopes/scope-project"],
                                                 "outcome": "denied", "confirmedAt": PREVIOUS_TIME}])

    def _build_through_client(self, broker, refusals, declared, previous=None, flip_on=None, script=None):
        clock = FakeClock()
        with mock.patch.object(rec, "COMMAND_RUNNER", pub.broker_run), clock.patch(), \
                mock.patch.object(pub.subprocess, "run", FakeBrokerThroughClient(broker, refusals, flip_on, script)):
            return pub.build_document(declared, MANAGEMENT, previous), clock

    @staticmethod
    def _is_probe(argv):
        return list(argv[:4]) == list(SHAPE_PROBE[:4])

    @staticmethod
    def _recoveries(logged):
        return sum("resolving every source again and probing again" in str(c) for c in logged.call_args_list)

    def test_an_edit_that_adds_no_source_is_recovered_from_its_refused_probes(self):
        # The digest changes after the sources resolved, and no source lookup is refused
        # for it: the first probe is, as not declared. One recovery pass resolves the
        # sources under the new digest and probes again.
        broker = FakeBroker(assets={FOLDER_A: ["team-a1", "team-a2"]})
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(broker, {}, _scope(folders=["111111111111"]),
                                                     flip_on=self._is_probe)
        self.assertEqual({p: r["outcome"] for p, r in self._rows(document).items()},
                         {"team-a1": "ok", "team-a2": "ok"})
        self.assertEqual(1, self._recoveries(logged))

    def test_a_source_whose_wait_ran_out_resolves_when_the_mount_catches_up_later(self):
        # The new folder is refused past the retry window and is given up; the mount then
        # catches up before the probes, which empties the window. The recovery pass
        # resolves the new folder too.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"], FOLDER_B: ["team-b"]})
        with mock.patch.object(pub, "log") as logged:
            document, clock = self._build_through_client(
                broker, {FOLDER_B: 10_000}, _scope(folders=["111111111111", "222222222222"]),
                flip_on=self._is_probe)
        self.assertGreater(sum(clock.slept), pub.SCOPE_ARGUMENT_RETRY_WINDOW_SECONDS / 2)
        self.assertEqual({p: r["outcome"] for p, r in self._rows(document).items()},
                         {"team-a": "ok", "team-b": "ok"})
        self.assertEqual(1, self._recoveries(logged))

    def test_a_catch_up_during_the_second_resolve_is_recovered_from(self):
        # A client failure after a wait sets caught_up before the real catch-up; that one
        # lands inside the second resolve, after the existing folder resolved again under
        # the old digest. Its members' probes are refused, and the recovery pass runs.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"], FOLDER_B: ["team-b"]})
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(
                broker, {}, _scope(folders=["111111111111", "222222222222"]),
                script={FOLDER_B: ["refuse", "fail", "refuse", "flip"]})
        self.assertEqual({p: r["outcome"] for p, r in self._rows(document).items()},
                         {"team-a": "ok", "team-b": "ok"})
        self.assertEqual(1, self._recoveries(logged))

    def test_a_second_resolve_that_gets_no_answer_keeps_the_first_passs(self):
        # The only source answers after the mount catches up; the second resolve then gets
        # no answer. Its first answer stands: the run publishes the member, not `error`.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        document, _ = self._build_through_client(
            broker, {}, _scope(folders=["111111111111"]),
            script={FOLDER_A: ["refuse", "refuse", "flip", "timeout"]})
        self.assertEqual(document["state"], pub.STATE_OK)
        self.assertEqual({p: r["outcome"] for p, r in self._rows(document).items()}, {"team-a": "ok"})

    def test_a_source_given_up_alone_is_asked_again_after_the_probes(self):
        # The only source is refused until its wait runs out, and the mount catches up just
        # after: no probe is refused, but the recovery pass asks the source once more.
        broker = FakeBroker(assets={FOLDER_B: ["team-b"]})
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(
                broker, {FOLDER_B: 10_000}, _scope(folders=["222222222222"]),
                flip_on=lambda argv: pub._scope_argument_wait.gave_up)
        self.assertEqual({p: r["outcome"] for p, r in self._rows(document).items()}, {"team-b": "ok"})
        self.assertEqual(1, self._recoveries(logged))

    def test_the_recovery_pass_keeps_a_sources_answer_its_second_lookup_did_not_repeat(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a"], FOLDER_B: ["team-b"]})
        document, _ = self._build_through_client(
            broker, {}, _scope(folders=["111111111111", "222222222222"]),
            flip_on=self._is_probe, script={FOLDER_A: ["answer", "fail"]})
        # The folder that failed in the recovery pass keeps its member, unconfirmed this run.
        self.assertEqual({p: r["outcome"] for p, r in self._rows(document).items()},
                         {"team-a": "unreachable", "team-b": "ok"})

    def test_the_recovery_pass_probes_again_only_what_a_refusal_left_unreachable(self):
        broker = FakeBroker(assets={FOLDER_A: ["a-denied", "b-ok", "c-lost"]}, probes={"a-denied": DENIED_STDERR})
        document, _ = self._build_through_client(
            broker, {}, _scope(folders=["111111111111"]),
            flip_on=lambda argv: self._is_probe(argv) and "c-lost" in argv)
        self.assertEqual(self._probed(broker), ["a-denied", "b-ok", "c-lost"])
        self.assertEqual({p: r["outcome"] for p, r in self._rows(document).items()},
                         {"a-denied": "denied", "b-ok": "ok", "c-lost": "ok"})

    def test_the_recovery_pass_carries_completeness_as_the_first_pass_does(self):
        # c-lost's first probe is refused and probed again in the recovery pass; its entry says
        # what that second listing said about completeness, as b-ok's says what its first did.
        warning = "WARNING: The following zones did not respond: us-east1-b. List results may be incomplete.\n"
        broker = FakeBroker(assets={FOLDER_A: ["b-ok", "c-lost", "d-whole"]},
                            warnings={"b-ok": warning, "c-lost": warning})
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(
                broker, {}, _scope(folders=["111111111111"]),
                flip_on=lambda argv: self._is_probe(argv) and "c-lost" in argv)
        self.assertEqual(1, self._recoveries(logged))
        # Its first probe was refused before the broker answered it, so its entry is the recovery pass's listing.
        self.assertEqual(1, sum(1 for argv in broker.calls if self._is_probe(argv) and "c-lost" in argv))
        incomplete = {"at": document["resolvedAt"], "clusters": [["us-central1", "prod"]], "complete": False,
                      "missingLocations": ["us-east1-b"]}
        self.assertEqual(document["clusters"]["b-ok"], incomplete)
        self.assertEqual(document["clusters"]["c-lost"], incomplete)
        self.assertEqual(document["clusters"]["d-whole"],
                         {"at": document["resolvedAt"], "clusters": [["us-central1", "prod"]], "complete": True})

    def test_the_recovery_pass_starts_no_wait_of_its_own(self):
        # A source the broker no longer declares (the edit removed it) is refused in the
        # recovery pass: it is answered at once, not waited for.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"], FOLDER_B: ["team-b"]})
        document, clock = self._build_through_client(
            broker, {}, _scope(folders=["111111111111", "222222222222"]),
            flip_on=self._is_probe, script={FOLDER_A: ["answer"] + ["refuse"] * 100})
        self.assertEqual([], clock.slept)
        self.assertEqual(self._rows(document)["team-b"]["outcome"], "ok")

    def test_the_recovery_pass_keeps_a_members_naming_its_second_call_did_not_repeat(self):
        # The Metrics Scope's member was named and probed `ok`; another source's refused probe
        # starts the recovery pass, whose naming call for the number fails. The member keeps
        # its first naming, and its row stays `ok`.
        broker = FakeBroker(scopes={"scope-p": ["777"]}, names={"777": "mon-proj-a"}, assets={FOLDER_A: ["team-a"]})
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(
                broker, {}, _scope(folders=["111111111111"], metricsScopes=["scope-p"]),
                flip_on=lambda argv: self._is_probe(argv) and "team-a" in argv,
                script={"777": ["answer", "fail"]})
        self.assertEqual(1, self._recoveries(logged))
        rows = self._rows(document)
        self.assertEqual(rows["mon-proj-a"]["outcome"], "ok")
        self.assertEqual(rows["team-a"]["outcome"], "ok")

    def test_a_member_whose_sources_kept_an_earlier_answer_keeps_its_previous_row(self):
        # The folder answered before the broker's scope.json changed, and every later lookup
        # of it gets no answer, so its member is never recorded under the new digest and its
        # probes are refused. Its previous row stands, as for a failed source.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"], FOLDER_B: ["team-b"]})
        document, _ = self._build_through_client(
            broker, {FOLDER_B: 1}, _scope(folders=["111111111111", "222222222222"]), previous,
            script={FOLDER_A: ["answer", "fail", "fail"]})
        rows = self._rows(document)
        self.assertEqual(rows["team-a"], previous["projects"][0])
        self.assertEqual(rows["team-b"]["outcome"], "ok")

    def test_a_kept_metrics_scopes_member_whose_naming_is_refused_keeps_its_previous_row(self):
        # The Metrics Scope answered before the broker's scope.json changed; its naming call
        # is then refused, and its later lookup gets no answer. The member reaches the rows
        # by the naming's outcome, not a probe, and still keeps its previous row.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "numbers": {"777": "mon-proj-a"},
                    "projects": [{"id": "mon-proj-a", "via": ["metricsScopes/scope-p"], "outcome": "ok",
                                  "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(scopes={"scope-p": ["777"]}, names={"777": "mon-proj-a"})
        document, _ = self._build_through_client(
            broker, {}, _scope(metricsScopes=["scope-p"]), previous,
            flip_on=lambda argv: list(argv[:3]) == ["gcloud", "projects", "describe"],
            script={"scope-p": ["answer", "fail"]})
        self.assertEqual(self._rows(document)["mon-proj-a"], previous["projects"][0])

    def test_a_kept_sources_member_that_answered_denied_stays_denied(self):
        # Only a refusal is replaced by the previous row: a probe that gcloud answered
        # `denied` this run says so, whatever happened to its source's later lookups.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "a-denied", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["a-denied"], FOLDER_B: ["team-b"]}, probes={"a-denied": DENIED_STDERR})
        document, _ = self._build_through_client(
            broker, {FOLDER_B: 10_000}, _scope(folders=["111111111111", "222222222222"]), previous,
            script={FOLDER_A: ["answer", "fail"]})
        self.assertEqual(self._rows(document)["a-denied"]["outcome"], "denied")

    def test_a_member_whose_naming_was_restored_keeps_its_previous_row(self):
        # The digest changes before the first probe. In the recovery pass the Metrics Scope
        # answers again but its naming call fails, so the naming is the first pass's, which
        # the new window does not hold: the re-probe is refused, and the previous row stands.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "numbers": {"777": "mon-proj-a"},
                    "projects": [{"id": "mon-proj-a", "via": ["metricsScopes/scope-p"], "outcome": "ok",
                                  "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(scopes={"scope-p": ["777"]}, names={"777": "mon-proj-a"})
        document, _ = self._build_through_client(
            broker, {}, _scope(metricsScopes=["scope-p"]), previous,
            flip_on=self._is_probe, script={"777": ["answer", "fail"]})
        self.assertEqual(self._rows(document)["mon-proj-a"], previous["projects"][0])

    def test_a_kept_sources_member_whose_probe_timed_out_reads_unreachable(self):
        # A declared source the broker never names (gave_up) starts the recovery pass. The
        # folder's second lookup fails, so its first answer is kept, and `p-slow` times out
        # on both probes. No refusal named it: the row says `unreachable`, not the previous `ok`.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "p-slow", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["p-slow", "team-a"]}, timeouts={"p-slow"})
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(
                broker, {FOLDER_B: 10_000}, _scope(folders=["111111111111", "222222222222"]), previous,
                script={FOLDER_A: ["answer", "fail"]})
        self.assertEqual(1, self._recoveries(logged))
        rows = self._rows(document)
        self.assertEqual(rows["p-slow"]["outcome"], "unreachable")
        self.assertEqual(rows["team-a"]["outcome"], "ok")

    def test_a_kept_sources_member_whose_probe_failed_in_the_client_reads_unreachable(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "p-reset", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["p-reset"]})
        document, _ = self._build_through_client(
            broker, {FOLDER_B: 10_000}, _scope(folders=["111111111111", "222222222222"]), previous,
            script={FOLDER_A: ["answer", "fail"], "p-reset": ["fail", "fail"]})
        self.assertEqual(self._rows(document)["p-reset"]["outcome"], "unreachable")

    def test_a_member_whose_refused_probe_then_timed_out_reads_unreachable(self):
        # The first probe is refused as not declared; the recovery pass records the member
        # again, and its second probe times out. The last answer is the run's answer.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(
                broker, {}, _scope(folders=["111111111111"]), previous,
                flip_on=self._is_probe, script={"team-a": ["answer", "timeout"]})
        self.assertEqual(1, self._recoveries(logged))
        self.assertEqual(self._rows(document)["team-a"]["outcome"], "unreachable")

    def test_a_kept_metrics_scopes_member_whose_naming_timed_out_reads_unreachable(self):
        # As the refused naming above, but the naming call times out: no refusal named the
        # number, so the previous row does not stand in.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "numbers": {"777": "mon-proj-a"},
                    "projects": [{"id": "mon-proj-a", "via": ["metricsScopes/scope-p"], "outcome": "ok",
                                  "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(scopes={"scope-p": ["777"]}, names={"777": "mon-proj-a"}, timeouts={"777"})
        document, _ = self._build_through_client(
            broker, {FOLDER_B: 10_000}, _scope(folders=["222222222222"], metricsScopes=["scope-p"]), previous,
            script={"scope-p": ["answer", "fail"]})
        self.assertEqual(self._rows(document)["mon-proj-a"]["outcome"], "unreachable")

    def test_a_probed_member_whose_naming_was_refused_reads_its_own_probe(self):
        # The folder lists the member, so its own probe decides its row: a client failure
        # reads `unreachable`, although the naming of its number by a Metrics Scope was refused.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "numbers": {"777": "mon-proj-a"},
                    "projects": [{"id": "mon-proj-a", "via": [FOLDER_A, "metricsScopes/scope-p"], "outcome": "ok",
                                  "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["mon-proj-a"]}, scopes={"scope-p": ["777"]}, names={"777": "mon-proj-a"})
        with mock.patch.object(rec, "_list_budget_seconds", return_value=pub.SCOPE_RECOVERY_MIN_SECONDS - 1):
            document, _ = self._build_through_client(
                broker, {}, _scope(folders=["111111111111"], metricsScopes=["scope-p"]), previous,
                script={"777": ["refuse"], "mon-proj-a": ["fail"]})
        self.assertEqual(self._rows(document)["mon-proj-a"]["outcome"], "unreachable")

    def test_a_refused_probe_keeps_its_previous_row_without_a_recovery_pass(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        with mock.patch.object(pub, "log") as logged, \
                mock.patch.object(rec, "_list_budget_seconds", return_value=pub.SCOPE_RECOVERY_MIN_SECONDS - 1):
            document, _ = self._build_through_client(broker, {}, _scope(folders=["111111111111"]), previous,
                                                     flip_on=self._is_probe)
        self.assertEqual(0, self._recoveries(logged))
        self.assertEqual(self._rows(document)["team-a"], previous["projects"][0])

    def test_the_recovery_pass_waits_for_nothing_after_an_earlier_wait(self):
        # A source refused and then caught up leaves the run's retry window open; a source the
        # broker refuses in the recovery pass is still answered at once.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"], FOLDER_B: ["team-b"]})
        _, clock = self._build_through_client(
            broker, {FOLDER_B: 1}, _scope(folders=["111111111111", "222222222222"]),
            flip_on=self._is_probe, script={FOLDER_A: ["answer", "answer"] + ["refuse"] * 100})
        self.assertEqual([pub.SCOPE_ARGUMENT_RETRY_SECONDS], clock.slept)

    def test_the_recovery_pass_runs_once(self):
        # A window that empties again before every probe: one recovery pass, then the rows
        # read as the probes left them.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        client = FakeBrokerThroughClient(broker, {})
        original = client.__call__

        def flip_every_probe(cmd, **kwargs):
            if self._is_probe(cmd[2:]):
                broker.window.clear()
            return original(cmd, **kwargs)

        clock = FakeClock()
        with mock.patch.object(pub, "log") as logged, mock.patch.object(rec, "COMMAND_RUNNER", pub.broker_run), \
                clock.patch(), mock.patch.object(pub.subprocess, "run", flip_every_probe):
            document = pub.build_document(_scope(folders=["111111111111"]), MANAGEMENT, None)
        self.assertEqual(1, self._recoveries(logged))
        self.assertEqual(self._rows(document)["team-a"]["outcome"], "unreachable")

    def test_a_refused_listing_of_a_direct_project_starts_no_recovery_pass(self):
        # A broker without the management project's variable refuses its listing as not
        # declared. That decides no row, so it must not cost a run a second resolve.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]}, direct=set())
        with mock.patch.object(pub, "log") as logged:
            document, _ = self._build_through_client(broker, {}, _scope(projects=["explicit-1"],
                                                                        folders=["111111111111"]))
        self.assertEqual(0, self._recoveries(logged))
        self.assertEqual(self._rows(document)["team-a"]["outcome"], "ok")
        self.assertEqual(list(document["clusters"]), ["team-a"])

    def test_no_recovery_pass_without_a_refused_probe_or_the_budget_for_one(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        with mock.patch.object(pub, "log") as logged:
            self._build_through_client(broker, {}, _scope(folders=["111111111111"]))
        self.assertEqual(0, self._recoveries(logged))
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        with mock.patch.object(pub, "log") as logged, \
                mock.patch.object(rec, "_list_budget_seconds", return_value=pub.SCOPE_RECOVERY_MIN_SECONDS - 1):
            document, _ = self._build_through_client(broker, {}, _scope(folders=["111111111111"]),
                                                     flip_on=self._is_probe)
        self.assertEqual(0, self._recoveries(logged))
        self.assertEqual(self._rows(document)["team-a"]["outcome"], "unreachable")

    def test_sources_resolved_before_the_mount_changed_are_resolved_again(self):
        # The existing folder sorts first and resolves under the old digest; the new one
        # waits for the mount, whose change empties the broker's member window. The run
        # resolves every source again, so the existing members' probes are admitted.
        broker = FakeBroker(assets={FOLDER_A: ["team-a1", "team-a2"], FOLDER_B: ["team-b1"]})
        with mock.patch.object(pub, "log") as logged:
            document, clock = self._build_through_client(
                broker, {FOLDER_B: 2}, _scope(folders=["111111111111", "222222222222"]))
        rows = self._rows(document)
        self.assertEqual({p: r["outcome"] for p, r in rows.items()},
                         {"team-a1": "ok", "team-a2": "ok", "team-b1": "ok"})
        self.assertEqual([pub.SCOPE_ARGUMENT_RETRY_SECONDS] * 2, clock.slept)
        self.assertIn("changed during the run; resolving every source again",
                      " ".join(str(c) for c in logged.call_args_list))

    def test_a_new_source_the_brokers_mount_catches_up_with_resolves_in_the_same_run(self):
        broker = FakeBroker(scopes={"scope-project": ["111"]}, names={"111": "mon-proj-a"})
        document, clock = self._build_through_client(
            broker, {"scope-project": 2}, _scope(metricsScopes=["scope-project"]))
        self.assertEqual(document["state"], pub.STATE_OK)
        self.assertEqual([row["id"] for row in document["projects"]], ["mon-proj-a"])
        self.assertEqual([pub.SCOPE_ARGUMENT_RETRY_SECONDS] * 2, clock.slept)

    def test_a_nearly_spent_budget_cuts_the_wait_to_what_is_left(self):
        # The Job's activeDeadlineSeconds is the listing budget plus 120 s, the length of
        # the retry window: a run whose budget is mostly spent must not wait the window out.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        budget = 14
        with mock.patch.object(rec, "_list_budget_seconds", return_value=budget):
            document, clock = self._build_through_client(broker, {FOLDER_A: 10_000}, _scope(folders=["111111111111"]))
        self.assertLessEqual(sum(clock.slept), budget)
        self.assertEqual([pub.SCOPE_ARGUMENT_RETRY_SECONDS], clock.slept)
        self.assertEqual(document["state"], pub.STATE_ERROR)  # the only source, and no earlier run

    def test_a_source_the_broker_always_refuses_is_carried_after_the_window(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"], FOLDER_B: ["team-b"]})
        pub._scope_argument_wait.reset()
        document, clock = self._build_through_client(
            broker, {FOLDER_A: 10_000}, _scope(folders=["111111111111", "222222222222"]), previous)
        self.assertLessEqual(sum(clock.slept), pub.SCOPE_ARGUMENT_RETRY_WINDOW_SECONDS)
        # It waited, and never caught up, so the sources were not resolved again.
        self.assertGreater(sum(clock.slept), pub.SCOPE_ARGUMENT_RETRY_WINDOW_SECONDS / 2)
        self.assertFalse(pub._scope_argument_wait.caught_up)
        rows = self._rows(document)
        # The refused folder keeps its row as it was; the other resolved and was probed.
        self.assertEqual(rows["team-a"], previous["projects"][0])
        self.assertEqual(rows["team-b"]["outcome"], "ok")

    def test_a_source_that_answers_empty_restamps_the_document(self):
        # A folder with no clusters today, and a Shared VPC host with no service projects,
        # answered: that is not a failed lookup.
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": []}
        for declared in (_scope(folders=["111111111111"]), _scope(sharedVpcHosts=["host-project"])):
            broker = FakeBroker(assets={FOLDER_A: []}, xpn={"host-project": []})
            document = self._build(broker, declared, previous)
            self.assertEqual((document["state"], document["projects"]), (pub.STATE_OK, []))
            self.assertNotEqual(document["resolvedAt"], PREVIOUS_TIME, declared)

    def test_one_source_that_answers_restamps_the_document(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": []}
        broker = FakeBroker(assets={FOLDER_B: ["team-b"]}, fail={FOLDER_A: "connection reset by peer"})
        document = self._build(broker, _scope(folders=["111111111111", "222222222222"]), previous)
        self.assertNotEqual(document["resolvedAt"], PREVIOUS_TIME)
        self.assertEqual(list(self._rows(document)), ["team-b"])
        # A declaration with no source at all has nothing to fail.
        document = self._build(FakeBroker(), _scope(projects=["explicit-1"]), previous)
        self.assertEqual((document["state"]), pub.STATE_OK)
        self.assertNotEqual(document["resolvedAt"], PREVIOUS_TIME)

    def test_a_listed_member_whose_probe_fails_keeps_its_old_confirmation(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]}, probes={"team-a": DENIED_STDERR})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]), previous)
        self.assertEqual(document["projects"], [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "denied", "confirmedAt": PREVIOUS_TIME}])

    def test_a_project_the_source_no_longer_lists_has_no_row(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "moved-out", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]), previous)
        self.assertEqual(list(self._rows(document)), ["team-a"])

    def test_the_run_has_one_broker_command_in_flight_at_a_time(self):
        broker = FakeBroker(assets={FOLDER_A: ["a-1-project", "a-2-project"], FOLDER_B: ["b-1-project"]},
                            xpn={"host-project": ["svc-proj-a"]}, scopes={"scope-project": ["111", "222"]},
                            names={"111": "mon-proj-a", "222": "mon-proj-b"})
        lock, state = threading.Lock(), {"now": 0, "most": 0}
        answer = broker.__call__

        def counted(argv, *, check, timeout):
            with lock:
                state["now"] += 1
                state["most"] = max(state["most"], state["now"])
            try:
                time.sleep(OVERLAP_WINDOW_SECONDS)
                return answer(argv, check=check, timeout=timeout)
            finally:
                with lock:
                    state["now"] -= 1

        with mock.patch.object(rec, "COMMAND_RUNNER", counted):
            document = pub.build_document(_scope(folders=["111111111111", "222222222222"], sharedVpcHosts=["host-project"],
                                                 metricsScopes=["scope-project"]), MANAGEMENT, None)
        self.assertEqual(len(document["projects"]), 6)
        self.assertEqual(state["most"], 1)

    def test_a_source_that_hangs_does_not_hold_the_run_past_its_budget(self):
        released = threading.Event()
        self.addCleanup(released.set)
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        answer = broker.__call__

        def hanging(argv, *, check, timeout):
            if argv[3] == f"--scope={FOLDER_A}":
                released.wait(SYNC_FAILURE_TIMEOUT_SECONDS)
            return answer(argv, check=check, timeout=timeout)

        started = time.monotonic()
        with mock.patch.object(rec, "_list_budget_seconds", return_value=SHORT_BUDGET_SECONDS), \
                mock.patch.object(rec, "LIST_GRACE_SECONDS", 0), mock.patch.object(rec, "COMMAND_RUNNER", hanging):
            document = pub.build_document(_scope(folders=[FOLDER_A.split("/")[1]]), MANAGEMENT, None)
        self.assertLess(time.monotonic() - started, SYNC_FAILURE_TIMEOUT_SECONDS)
        # The one source did not answer and no earlier run resolved.
        self.assertEqual((document["state"], document["projects"]), (pub.STATE_ERROR, []))

    def test_a_declaration_without_a_scope_block_resolves_nothing(self):
        broker = FakeBroker()
        document = self._build(broker, {"present": False, "folders": ["111111111111"]})
        # No lookup runs; only the management project is listed, for the clusters map.
        self.assertEqual((document["state"], document["projects"]), (pub.STATE_OK, []))
        self.assertEqual(broker.calls, [[*SHAPE_PROBE[:5], MANAGEMENT, SHAPE_PROBE[6]]])


class ConsoleFieldsTest(unittest.TestCase):
    """The console scope page's optional keys (#10228): containers, boundary and retiring."""
    setUp = BuildDocumentTest.setUp
    _build = BuildDocumentTest._build

    def _previous(self, rows, retiring=None):
        document = {"v": 1, "resolvedAt": PREVIOUS_TIME, "memberHash": "sha256:x", "state": "ok",
                    "excludedProjects": [], "projects": [
                        {"id": p, "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME} for p in rows]}
        if retiring:
            document["retiring"] = retiring
        return pub.parse_document(json.dumps(document))

    def test_containers_and_boundary_are_the_reconciles(self):
        document = self._build(FakeBroker(assets={FOLDER_A: ["team-a", "team-b"]}), _scope(folders=["111111111111"]))
        self.assertIs(document["boundary"], True)
        self.assertEqual(document["containers"], [{"id": FOLDER_A, "outcome": "ok", "projects": 2}])

    def test_a_declaration_with_no_scope_block_reads_as_no_boundary(self):
        document = self._build(FakeBroker(), {"present": False})
        self.assertIs(document["boundary"], False)
        self.assertNotIn("containers", document)

    def test_a_project_that_left_starts_retiring_then_goes_on_the_next_clean_run(self):
        broker = lambda: FakeBroker(assets={FOLDER_A: ["team-a"]})
        first = self._build(broker(), _scope(folders=["111111111111"]), self._previous(["team-a", "team-gone"]))
        self.assertEqual(first["retiring"], [{"id": "team-gone", "via": [FOLDER_A], "absentSince": first["resolvedAt"]}])
        self.assertEqual([r["id"] for r in first["projects"]], ["team-a"], "a retiring project is never a row")
        second = self._build(broker(), _scope(folders=["111111111111"]), pub.parse_document(json.dumps(first)))
        self.assertNotIn("retiring", second, "the next clean run drops it, as the reconcile prunes it")

    def test_a_run_with_a_failed_source_starts_nothing_retiring_and_drops_nothing(self):
        previous = self._previous(["team-a", "team-b"],
                                  retiring=[{"id": "team-old", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}])
        document = self._build(FakeBroker(assets={FOLDER_B: ["team-z"]}, fail={FOLDER_A: "connection reset by peer"}),
                               _scope(folders=["111111111111", "222222222222"]), previous)
        self.assertEqual(document["retiring"], [{"id": "team-old", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}],
                         "a member a failed source could not list is not known to have left")

    def test_a_project_present_again_leaves_retiring(self):
        previous = self._previous(["team-a"], retiring=[{"id": "team-b", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}])
        document = self._build(FakeBroker(assets={FOLDER_A: ["team-a", "team-b"]}), _scope(folders=["111111111111"]),
                               previous)
        self.assertNotIn("retiring", document)
        self.assertIn("team-b", [r["id"] for r in document["projects"]])

    def test_a_project_present_again_leaves_retiring_even_on_a_run_with_a_failed_source(self):
        previous = self._previous(["team-a"], retiring=[{"id": "team-b", "via": [FOLDER_B], "absentSince": PREVIOUS_TIME}])
        document = self._build(FakeBroker(assets={FOLDER_B: ["team-b"]}, fail={FOLDER_A: "connection reset by peer"}),
                               _scope(folders=["111111111111", "222222222222"]), previous)
        self.assertNotIn("team-b", {e["id"] for e in document.get("retiring", [])})
        self.assertIn("team-b", [r["id"] for r in document["projects"]])

    def test_an_edited_document_with_an_id_in_both_still_prunes_it(self):
        # Never written by this program, but a hand edit could leave a previous row that is
        # also retiring: the run treats it as already retiring, so it goes, not restarts.
        previous = self._previous(["team-a", "team-gone"],
                                  retiring=[{"id": "team-gone", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}])
        document = self._build(FakeBroker(assets={FOLDER_A: ["team-a"]}), _scope(folders=["111111111111"]), previous)
        self.assertNotIn("retiring", document)

    def test_removing_the_scope_block_retires_nothing(self):
        # As in the reconcile: with no block, nothing is known to have left.
        previous = self._previous(["team-a", "team-b"],
                                  retiring=[{"id": "team-old", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}])
        document = self._build(FakeBroker(), {"present": False}, previous)
        self.assertEqual(document["retiring"], [{"id": "team-old", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}])

    def test_a_member_left_unnamed_makes_the_run_unclean(self):
        # Every source answered, but a Metrics Scope number could not be named: the run did not
        # place every member, so a project missing from the rows is not known to have left.
        previous = self._previous(["team-a", "team-gone"])
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]}, scopes={"scope-project": ["111"]},
                            fail={"111": "ERROR: PERMISSION_DENIED"})
        document = self._build(broker, _scope(folders=["111111111111"], metricsScopes=["scope-project"]), previous)
        self.assertNotIn("retiring", document)

    def test_an_over_cap_member_has_not_left(self):
        # Over the cap it gets no row, but the declaration still resolves it: not retiring.
        previous = self._previous(["team-a", "team-b", "team-c"])
        document = self._build(FakeBroker(assets={FOLDER_A: ["team-a", "team-b", "team-c"]}),
                               _scope(folders=["111111111111"], maxProjects=2), previous)
        row_ids = {r["id"] for r in document["projects"]}
        retiring_ids = {e["id"] for e in document.get("retiring", [])}
        self.assertLess(len(row_ids), 3, "the cap left a member without a row")
        self.assertEqual(retiring_ids, set(), "an over-cap member is still in the resolved set")

    def test_no_id_is_ever_both_a_row_and_retiring(self):
        for previous_rows, listed in ((["a", "b", "c"], ["a"]), (["a"], ["a", "b"]), (["x"], ["y"])):
            with self.subTest(previous_rows=previous_rows, listed=listed):
                document = self._build(FakeBroker(assets={FOLDER_A: [f"team-{p}" for p in listed]}),
                                       _scope(folders=["111111111111"]),
                                       self._previous([f"team-{p}" for p in previous_rows]))
                self.assertFalse({r["id"] for r in document["projects"]} & {e["id"] for e in document.get("retiring", [])})


class ConsoleFieldsDocumentTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(pub, "log")
        p.start()
        self.addCleanup(p.stop)

    def test_parse_document_keeps_well_formed_retiring_entries_only(self):
        good = {"id": "team-gone", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}
        raw = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [],
               "retiring": [good, {"id": "", "via": [], "absentSince": "x"}, {"id": "bad", "via": "x", "absentSince": "x"},
                            "not an object"]}
        self.assertEqual(pub.parse_document(json.dumps(raw))["retiring"], [good])
        raw["retiring"] = "nonsense"
        self.assertNotIn("retiring", pub.parse_document(json.dumps(raw)))

    def test_an_error_document_carries_retiring_and_no_boundary(self):
        previous = {"projects": [], "retiring": [{"id": "team-gone", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME}]}
        document = pub.error_document(None, previous)
        self.assertEqual(document["retiring"], previous["retiring"])
        self.assertNotIn("boundary", document, "an error document's boundary is unknown")

    def test_retiring_goes_before_a_row(self):
        rows = [{"id": f"p{i:029d}", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME} for i in range(50)]
        retiring = [{"id": f"r{i:029d}", "via": [FOLDER_A], "absentSince": PREVIOUS_TIME} for i in range(400)]
        doc = {"v": 1, "resolvedAt": PREVIOUS_TIME, "memberHash": MEMBER_HASH_VECTOR_HASH, "state": pub.STATE_OK,
               "excludedProjects": [], "projects": rows, "retiring": retiring, "boundary": True}
        size = lambda d: len(json.dumps(d, separators=(",", ":")).encode())
        without_retiring = {k: v for k, v in doc.items() if k != "retiring"}
        without_retiring["retiringOmitted"] = 400
        # A budget the document misses only by its retiring list: the rows still publish.
        with mock.patch.object(pub, "MAX_DOCUMENT_BYTES", size(without_retiring)):
            published = json.loads(pub.encode_document(doc))
        self.assertNotIn("retiring", published)
        self.assertEqual(published["retiringOmitted"], 400)
        self.assertEqual(published["state"], pub.STATE_OK)
        self.assertEqual(len(published["projects"]), 50)

class MainTest(unittest.TestCase):
    PREVIOUS = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "excludedProjects": ["legacy-1"], "projects": [
        {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.scope_file = Path(tmp.name) / "scope.json"
        self.scope_file.write_text(json.dumps(_scope(folders=["111111111111"])))
        self.env = {"POD_NAMESPACE": "kube-agents", "KUBEAGENTS_RESOLVED_SCOPE_CONFIGMAP": "pa-resolved-scope",
                    "KUBEAGENTS_SCOPE_FILE": str(self.scope_file), "KUBEAGENTS_MANAGEMENT_PROJECT": MANAGEMENT}
        for p in (mock.patch.object(rec, "log"), mock.patch.object(pub, "log"),
                  mock.patch.object(rec, "COMMAND_RUNNER", None)):
            p.start()
            self.addCleanup(p.stop)

    def _main(self, env=None, read=None, write=None, broker=None):
        broker = broker or FakeBroker(assets={FOLDER_A: ["team-a"]})
        with mock.patch.dict(pub.os.environ, env if env is not None else self.env, clear=True), \
                mock.patch.object(pub, "read_previous", **(read or {"return_value": (self.PREVIOUS, "42", None)})), \
                mock.patch.object(pub, "write_document", **(write or {})) as written, \
                mock.patch.object(pub, "broker_run", broker):
            code = pub.main()
        document = json.loads(written.call_args[0][2]) if written.called else None
        return code, document, written

    def test_a_run_writes_at_the_version_it_read_and_exits_0(self):
        code, document, written = self._main()
        self.assertEqual(code, pub.EXIT_WRITTEN)
        self.assertEqual(written.call_args[0][:2], ("kube-agents", "pa-resolved-scope"))
        self.assertEqual(written.call_args[0][3], "42")
        self.assertEqual(document["state"], pub.STATE_OK)
        self.assertEqual(document["projects"][0]["id"], "team-a")

    def test_rows_that_read_denied_still_exit_0(self):
        code, document, _ = self._main(broker=FakeBroker(assets={FOLDER_A: ["team-a"]},
                                                         probes={"team-a": DENIED_STDERR}))
        self.assertEqual((code, document["projects"][0]["outcome"]), (pub.EXIT_WRITTEN, "denied"))

    def test_an_unreadable_scope_publishes_error_and_keeps_the_previous_rows(self):
        self.scope_file.write_text("{not json")
        self.PREVIOUS = dict(self.PREVIOUS, numbers={"111": "mon-proj-a"},
                             carried=[{"id": "999", "via": ["metricsScopes/scope-project"], "outcome": "denied"}])
        code, document, _ = self._main()
        self.assertEqual((document["numbers"], document["carried"]), (self.PREVIOUS["numbers"], self.PREVIOUS["carried"]))
        self.assertEqual(code, pub.EXIT_WRITTEN)
        self.assertEqual((document["state"], document["memberHash"]), (pub.STATE_ERROR, ""))
        self.assertEqual(document["projects"], self.PREVIOUS["projects"])
        self.assertEqual(document["excludedProjects"], ["legacy-1"])

    def test_an_empty_or_unset_management_project_still_reserves_the_first_cap_slot(self):
        # The reconcile then counts the broker's gcloud config project, which the Job cannot see,
        # so the slot stays reserved: at maxProjects 2 a folder of two crosses the cap whether
        # the management project is named or not; at 3 it fits. Neither case is an error.
        assets = {FOLDER_A: ["team-a", "team-b"]}
        unset = {k: v for k, v in self.env.items() if k != "KUBEAGENTS_MANAGEMENT_PROJECT"}
        for cap, want in ((2, []), (3, ["team-a", "team-b"])):
            self.scope_file.write_text(json.dumps(_scope(maxProjects=cap, folders=["111111111111"])))
            for env in (self.env, dict(self.env, KUBEAGENTS_MANAGEMENT_PROJECT=""), unset):
                code, document, _ = self._main(env=env, broker=FakeBroker(assets=assets))
                self.assertEqual((code, document["state"]), (pub.EXIT_WRITTEN, pub.STATE_OK))
                self.assertEqual([row["id"] for row in document["projects"]], want, (cap, env))

    def test_an_error_run_over_a_malformed_previous_row_writes_and_exits_0(self):
        self.scope_file.write_text("{not json")
        raw = json.dumps({"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok",
                          "projects": [{"id": "x-project", "via": [FOLDER_A]}]})
        code, document, _ = self._main(read={"return_value": (pub.parse_document(raw), "42", None)})
        self.assertEqual((code, document["state"], document["projects"]), (pub.EXIT_WRITTEN, pub.STATE_ERROR, []))

    def test_a_configmap_that_cannot_be_read_or_written_exits_non_zero(self):
        code, _, written = self._main(read={"side_effect": urllib.error.URLError("no route")})
        self.assertEqual(code, pub.EXIT_NOT_WRITTEN)
        written.assert_not_called()
        conflict = urllib.error.HTTPError("u", 409, "Conflict", {}, None)
        self.addCleanup(conflict.close)
        code, _, _ = self._main(write={"side_effect": conflict})
        self.assertEqual(code, pub.EXIT_NOT_WRITTEN)

    def test_without_its_namespace_or_configmap_it_writes_nothing(self):
        env = {k: v for k, v in self.env.items() if k != "POD_NAMESPACE"}
        code, _, written = self._main(env=env)
        self.assertEqual(code, pub.EXIT_NOT_WRITTEN)
        written.assert_not_called()


class ClustersMapTest(unittest.TestCase):
    """The `clusters` map: member projects' clusters, from the probes the run already makes (#5621)."""

    setUp = BuildDocumentTest.setUp
    _build = BuildDocumentTest._build

    def test_a_probed_member_lists_its_clusters(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a", "team-b"]})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]))
        self.assertEqual(document["clusters"], {
            MANAGEMENT: {"at": document["resolvedAt"], "clusters": [["us-central1", "prod"]], "complete": True},
            "team-a": {"at": document["resolvedAt"], "clusters": [["us-central1", "prod"]], "complete": True},
            "team-b": {"at": document["resolvedAt"], "clusters": [["us-central1", "prod"]], "complete": True},
        })

    def test_management_and_explicit_projects_are_in_the_map_with_no_row(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a", "explicit-1", MANAGEMENT]},
                            listings={MANAGEMENT: "hub us-east1\n", "explicit-2": "edge europe-west1\n"})
        document = self._build(broker, _scope(projects=["explicit-1", "explicit-2"], folders=[FOLDER_A.split("/")[1]]))
        self.assertEqual(sorted(document["clusters"]), sorted(["team-a", "explicit-1", "explicit-2", MANAGEMENT]))
        self.assertEqual(document["clusters"][MANAGEMENT], {"at": document["resolvedAt"], "clusters": [["us-east1", "hub"]], "complete": True})
        self.assertEqual(document["clusters"]["explicit-2"],
                         {"at": document["resolvedAt"], "clusters": [["europe-west1", "edge"]], "complete": True})
        self.assertEqual([row["id"] for row in document["projects"]], ["team-a"])
        self.assertNotIn("explicit-2", [row["id"] for row in document.get("carried", [])])

    def test_a_scope_with_no_source_still_maps_management_and_explicit_projects(self):
        # #7106: the operator runs the publisher for a scope of explicit projects
        # alone, or no scope block. With nothing to resolve the run makes no
        # resolution lookup and writes no row, and the map still lists the
        # management project's and the explicit projects' clusters.
        for name, declared, mapped in (
            ("explicit projects only", _scope(projects=["explicit-1", "explicit-2"]), ["explicit-1", "explicit-2", MANAGEMENT]),
            ("no scope block", {"present": False}, [MANAGEMENT]),
        ):
            with self.subTest(name):
                broker = FakeBroker(listings={MANAGEMENT: "hub us-east1\n", "explicit-2": "edge europe-west1\n"})
                document = self._build(broker, declared)
                self.assertEqual(document["state"], "ok")
                self.assertEqual(document["projects"], [])
                self.assertEqual(sorted(document["clusters"]), sorted(mapped))
                self.assertEqual(document["clusters"][MANAGEMENT], {"at": document["resolvedAt"], "clusters": [["us-east1", "hub"]], "complete": True})
                # Only `clusters list` reached the broker: no asset search, Shared VPC or Metrics Scope lookup.
                self.assertEqual({tuple(argv[:4]) for argv in broker.calls}, {tuple(SHAPE_PROBE[:4])})

    def test_excluded_and_over_cap_explicit_projects_are_not_listed(self):
        # maxProjects 3: the management project, explicit-a and explicit-b fill it; explicit-c is
        # over the cap, legacy-1 is excluded. Neither is listed, so neither reaches the broker.
        broker = FakeBroker()
        document = self._build(broker, _scope(maxProjects=3, projects=["explicit-a", "explicit-b", "explicit-c",
                                                                       "legacy-1"],
                                              folders=[FOLDER_A.split("/")[1]], exclude={"projects": ["legacy-*"]}))
        self.assertEqual(sorted(document["clusters"]), ["explicit-a", "explicit-b", MANAGEMENT])
        listed = [argv[5] for argv in broker.calls if argv[:4] == list(SHAPE_PROBE[:4])]
        self.assertNotIn("legacy-1", listed)
        self.assertNotIn("explicit-c", listed)

    def test_a_management_project_the_broker_cannot_take_is_not_listed(self):
        # A domain-scoped harness project fails the broker's project-ID check, so listing it would
        # only add a refused request, and an audit line, to every run.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        declared = _scope(folders=[FOLDER_A.split("/")[1]])
        with mock.patch.object(rec, "COMMAND_RUNNER", broker):
            document = pub.build_document(declared, "example.com:hub", None)
        listed = [argv[5] for argv in broker.calls if argv[:4] == list(SHAPE_PROBE[:4])]
        self.assertNotIn("example.com:hub", listed)
        self.assertNotIn("example.com:hub", document.get("clusters", {}))

    def test_a_failed_listing_of_a_direct_project_keeps_its_previous_entry(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [],
                    "clusters": {MANAGEMENT: {"at": PREVIOUS_TIME, "clusters": [["us-east1", "hub"]]},
                                 "explicit-1": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "edge"]]}}}
        declared = _scope(projects=["explicit-1", "explicit-2"], folders=[FOLDER_A.split("/")[1]])
        for name, broker in {
            "denied": FakeBroker(probes={MANAGEMENT: DENIED_STDERR, "explicit-1": DENIED_STDERR,
                                         "explicit-2": DENIED_STDERR}),
            "timed out": FakeBroker(timeouts={MANAGEMENT, "explicit-1", "explicit-2"}),
            # A broker that admits neither directly: one without the management project's
            # variable, or whose scope.json mount is behind the Job's.
            "refused by the broker": FakeBroker(direct=set()),
        }.items():
            with self.subTest(name):
                if name == "refused by the broker":
                    with mock.patch.object(rec, "COMMAND_RUNNER", broker):
                        document = pub.build_document(declared, MANAGEMENT, previous)
                else:
                    document = self._build(broker, declared, previous)
                self.assertEqual(document["clusters"], previous["clusters"])
                self.assertNotIn("explicit-2", document["clusters"], "never an empty list for an unread project")

    def test_a_failed_probe_keeps_the_last_good_list_never_an_empty_one(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}],
            "clusters": {"team-a": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"], ["us-east1", "b"]]}}}
        for name, broker in {
            "denied": FakeBroker(assets={FOLDER_A: ["team-a"]}, probes={"team-a": DENIED_STDERR}),
            "timed out": FakeBroker(assets={FOLDER_A: ["team-a"]}, timeouts={"team-a"}),
            "source failed": FakeBroker(fail={FOLDER_A: "connection reset by peer"}),
        }.items():
            with self.subTest(name):
                document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]), previous)
                self.assertEqual(document["clusters"]["team-a"],
                                 {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"], ["us-east1", "b"]]})

    def test_a_failed_probe_with_no_earlier_list_has_no_entry(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a", "team-b"]},
                            probes={"team-b": DENIED_STDERR, MANAGEMENT: DENIED_STDERR})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]))
        self.assertEqual(list(document["clusters"]), ["team-a"])

    def test_a_project_that_left_the_scope_leaves_the_map(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "gone", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}],
            "clusters": {"gone": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]]}}}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]), previous)
        self.assertEqual(list(document["clusters"]), [MANAGEMENT, "team-a"])

    def test_the_projects_rows_are_the_same_with_and_without_the_map(self):
        # The map is for readers that list clusters. It must never change the rows, which
        # are what the gateway and the operator admit.
        declared = _scope(projects=["explicit-1"], folders=[FOLDER_A.split("/")[1]])
        assets = {FOLDER_A: ["team-a", "team-b", "explicit-1", MANAGEMENT]}
        # One clock for both builds: an `ok` row stamps confirmedAt with its build's
        # time, so two builds a second apart would differ by the timestamp alone.
        with mock.patch.object(pub, "_now", return_value=BUILD_TIME):
            with_map = self._build(FakeBroker(assets=assets, probes={"team-b": DENIED_STDERR}), declared)
            with mock.patch.object(pub, "_clusters_map", return_value={}):
                without = self._build(FakeBroker(assets=assets, probes={"team-b": DENIED_STDERR}), declared)
        self.assertNotIn("clusters", without)
        for key in ("projects", "excludedProjects", "state", "memberHash"):
            self.assertEqual(json.dumps(with_map[key]), json.dumps(without[key]), key)

    def test_a_previous_documents_map_is_cleaned_on_read(self):
        raw = json.dumps({"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [], "clusters": {
            "ok": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]]},
            "no-at": {"clusters": [["us-east1", "a"]]},
            "bad-pair": {"at": PREVIOUS_TIME, "clusters": [["us-east1"]]},
            "bad-type": {"at": PREVIOUS_TIME, "clusters": "us-east1/a"},
            "not-a-dict": ["us-east1", "a"],
            "bad-at": {"at": "yesterday", "clusters": [["us-east1", "a"]]},
        }})
        # #10680: a map left in a previous document is not kept; the previous run's listings
        # come back from its listing object (main), cleaned the same way.
        self.assertNotIn("clusters", pub.parse_document(raw))
        self.assertEqual(pub._clean_clusters(json.loads(raw)["clusters"]),
                         {"ok": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]]}})

    def test_rows_that_fit_publish_whatever_the_listing_size(self):
        # The listings no longer share the document's budget: a large listing costs the
        # rows nothing.
        rows = [{"id": f"p{i:029d}", "via": ["folders/111111111111"], "outcome": "ok",
                 "confirmedAt": PREVIOUS_TIME} for i in range(4000)]
        clusters = {r["id"]: {"at": PREVIOUS_TIME, "clusters": [["us-central1", f"cluster-{j:02d}"] for j in range(10)]}
                    for r in rows}
        doc = {"v": 1, "resolvedAt": PREVIOUS_TIME, "memberHash": MEMBER_HASH_VECTOR_HASH,
               "state": pub.STATE_OK, "excludedProjects": [], "projects": rows, "clusters": clusters}
        with mock.patch.object(pub, "write_listing"), mock.patch.object(pub, "log"):
            pub.attach_listing(doc, "kube-agents", "pa-scope-clusters")
            published = json.loads(pub.encode_document(doc))
        self.assertEqual(published["state"], pub.STATE_OK)
        self.assertEqual(len(published["projects"]), 4000)
        self.assertNotIn("clusters", published)
        self.assertEqual(published[pub.DOC_CLUSTERS_REF]["name"], "pa-scope-clusters")

    def test_an_ok_probe_with_no_clusters_writes_an_empty_list(self):
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}],
            "clusters": {"team-a": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "gone"]]}}}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]}, listings={"team-a": ""})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]), previous)
        self.assertEqual(document["clusters"]["team-a"], {"at": document["resolvedAt"], "clusters": [], "complete": True})

    def test_the_listing_is_sorted(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]},
                            listings={"team-a": "zeta us-west1\nalpha us-west1\nbeta asia-east1\n"})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]))
        self.assertEqual(document["clusters"]["team-a"]["clusters"],
                         [["asia-east1", "beta"], ["us-west1", "alpha"], ["us-west1", "zeta"]])

    def test_the_document_never_carries_the_map_or_the_old_omitted_mark(self):
        # #10680: the map goes only to the listing object, so no document carries it, and
        # the mark that said it was dropped for size is gone with it.
        base = {"v": 1, "resolvedAt": PREVIOUS_TIME, "memberHash": MEMBER_HASH_VECTOR_HASH,
                "state": pub.STATE_OK, "excludedProjects": [], "projects": []}
        with_map = {**base, "clusters": {"team-a": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]]}}}
        for name in ("pa-scope-clusters", None):
            document = json.loads(json.dumps(with_map))
            with mock.patch.object(pub, "write_listing"), mock.patch.object(pub, "log"):
                pub.attach_listing(document, "kube-agents", name)
            published = json.loads(pub.encode_document(document))
            self.assertNotIn("clusters", published)
            self.assertNotIn("clustersOmitted", published)

    def test_a_thousand_clusters_fit_well_inside_the_budget(self):
        # The design's target: about 40 bytes a cluster, so 1,000 clusters across 100
        # member projects cost about 40 KiB of the 900 KiB the ConfigMap allows.
        base = {"v": 1, "resolvedAt": PREVIOUS_TIME, "memberHash": MEMBER_HASH_VECTOR_HASH,
                "state": pub.STATE_OK, "excludedProjects": [], "projects": []}
        clusters = {f"p{i:029d}": {"at": PREVIOUS_TIME,
                                   "clusters": [["us-central1", f"cluster-{j:02d}"] for j in range(10)]}
                    for i in range(100)}
        without = len(pub.encode_document(base).encode())
        text = pub.encode_document({**base, "clusters": clusters})
        self.assertEqual(json.loads(text)["state"], pub.STATE_OK)
        self.assertLess(len(text.encode()) - without, 48 * 1024)


class TheMemberHashLivesInScopePolicy(unittest.TestCase):
    """scope_policy.member_hash is the one hash (the broker reads it without the
    publisher's imports); its constants are the reconcile's and the publisher's."""

    def test_its_constants_are_the_reconciles(self):
        self.assertEqual(scope_policy.MEMBER_HASH_LIST_KEYS, pub.MEMBER_HASH_LIST_KEYS)
        self.assertEqual(
            scope_policy.MEMBER_HASH_LIST_KEYS[3:], (rec.SELECTOR_KIND_SHARED_VPC, rec.SELECTOR_KIND_METRICS_SCOPE)
        )
        self.assertEqual(scope_policy.MEMBER_HASH_CAP_KEY, rec.SCOPE_MAX_PROJECTS_KEY)
        self.assertEqual(scope_policy.MEMBER_HASH_DEFAULT_CAP, rec.RESOLVED_SET_CAP)
        self.assertEqual(scope_policy.MEMBER_HASH_PREFIX, pub.MEMBER_HASH_PREFIX)
        self.assertEqual((scope_policy.MEMBER_HASH_EXCLUDE_KEY, scope_policy.MEMBER_HASH_EXCLUDE_PROJECTS_KEY), (pub.EXCLUDE_KEY, pub.EXCLUDE_PROJECTS_KEY))

    def test_the_policys_hash_is_the_shared_vector(self):
        self.assertEqual(scope_policy.member_hash(json.loads(MEMBER_HASH_VECTOR_INPUT)), MEMBER_HASH_VECTOR_HASH)
        for cap in (None, 0, -1, True, "5", 7):
            declared = {"projects": ["b", "a", "a", 3], "maxProjects": cap}
            self.assertEqual(scope_policy.member_hash(declared), pub.member_hash(declared))


if __name__ == "__main__":
    unittest.main()


class ListingObjectTest(unittest.TestCase):
    """The cluster listings' own ConfigMap (#9662)."""

    CLUSTERS = {"team-a": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"], ["us-east1", "b"]]},
                "team-b": {"at": PREVIOUS_TIME, "clusters": []}}

    def _document(self):
        return {"v": 1, "resolvedAt": "2026-12-15T10:00:00Z", "memberHash": MEMBER_HASH_VECTOR_HASH,
                "state": pub.STATE_OK, "excludedProjects": [], "projects": [], "clusters": dict(self.CLUSTERS)}

    def test_the_listing_bytes_are_stable_and_round_trip_through_the_pointer(self):
        data = pub.encode_listing(self.CLUSTERS)
        self.assertEqual(data, pub.encode_listing(dict(reversed(list(self.CLUSTERS.items())))),
                         "the same map gives the same bytes, whatever its key order")
        ref = {"name": "pa-scope-clusters", "resolvedAt": "t", "sha256": hashlib.sha256(data).hexdigest()}
        self.assertEqual(pub.decode_listing(data, ref), self.CLUSTERS)

    def test_bytes_that_dont_match_the_pointer_are_not_read(self):
        data = pub.encode_listing(self.CLUSTERS)
        other = pub.encode_listing({"team-x": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "x"]]}})
        ref = {"name": "pa-scope-clusters", "resolvedAt": "t", "sha256": hashlib.sha256(data).hexdigest()}
        for case, (blob, pointer) in {
            "another run's bytes": (other, ref),
            "bytes cut short": (data[:-4], ref),
            "no pointer": (data, None),
            "a pointer with no digest": (data, {"name": "pa-scope-clusters"}),
        }.items():
            with self.subTest(case):
                self.assertIsNone(pub.decode_listing(blob, pointer))

    def test_it_writes_the_listing_first_and_points_to_it(self):
        document = self._document()
        with mock.patch.object(pub, "write_listing") as write:
            pub.attach_listing(document, "kube-agents", "pa-scope-clusters")
        write.assert_called_once()
        namespace, name, data = write.call_args[0]
        self.assertEqual((namespace, name), ("kube-agents", "pa-scope-clusters"))
        self.assertEqual(document[pub.DOC_CLUSTERS_REF], {"name": "pa-scope-clusters", "resolvedAt": "2026-12-15T10:00:00Z",
                                                          "sha256": hashlib.sha256(data).hexdigest()})
        self.assertEqual(pub.decode_listing(data, document[pub.DOC_CLUSTERS_REF]), self.CLUSTERS)
        self.assertNotIn("clusters", document, "the map goes only to the listing object (#10680)")

    def test_a_refused_listing_write_is_marked_with_a_fixed_code(self):
        # No pointer and no map: the mark says why the listings read unread, with the API's
        # status as a fixed code and never its message, which can carry names (#10680).
        cases = (
            (urllib.error.HTTPError("u", 403, "configmaps \"pa-scope-clusters\" is forbidden: User \"x\"", {}, None), "forbidden"),
            (urllib.error.HTTPError("u", 404, "not found", {}, None), "not-found"),
            (urllib.error.HTTPError("u", 500, "boom", {}, None), "api-error"),
            (OSError("connection reset"), "api-error"),
        )
        for error, code in cases:
            with self.subTest(code=code, error=type(error).__name__):
                document = self._document()
                with mock.patch.object(pub, "write_listing", side_effect=error), mock.patch.object(pub, "log"):
                    pub.attach_listing(document, "kube-agents", "pa-scope-clusters")
                self.assertNotIn(pub.DOC_CLUSTERS_REF, document)
                self.assertNotIn("clusters", document)
                self.assertEqual(document[pub.DOC_CLUSTERS_UNWRITTEN], {"code": code, "projects": len(self.CLUSTERS)})
                self.assertIn(code, pub.LISTING_UNWRITTEN_CODES)
                self.assertNotIn("forbidden:", json.dumps(document), "no API message in the document")

    def test_a_written_listing_carries_no_unwritten_mark(self):
        document = self._document()
        with mock.patch.object(pub, "write_listing"):
            pub.attach_listing(document, "kube-agents", "pa-scope-clusters")
        self.assertNotIn(pub.DOC_CLUSTERS_UNWRITTEN, document)
        self.assertNotIn(pub.DOC_CLUSTERS_OVERFLOW, document)

    def test_a_listing_over_its_budget_is_not_written_and_is_marked(self):
        document = self._document()
        with mock.patch.object(pub, "LISTING_BUDGET", 10), mock.patch.object(pub, "write_listing") as write, \
                mock.patch.object(pub, "log"):
            pub.attach_listing(document, "kube-agents", "pa-scope-clusters")
        write.assert_not_called()
        self.assertNotIn(pub.DOC_CLUSTERS_REF, document)
        self.assertEqual(document[pub.DOC_CLUSTERS_OVERFLOW], 2)
        self.assertEqual(json.loads(pub.encode_document(document))["state"], pub.STATE_OK,
                         "the rows still publish")

    def test_a_listing_past_the_readers_inflate_bound_is_an_overflow(self):
        # The gateway inflates no more than LISTING_MAX_JSON_BYTES; a listing that would pass
        # it is marked like one over the gzip budget, not written for readers to refuse.
        document = self._document()
        with mock.patch.object(pub, "LISTING_MAX_JSON_BYTES", 10), mock.patch.object(pub, "write_listing") as write, \
                mock.patch.object(pub, "log"):
            pub.attach_listing(document, "kube-agents", "pa-scope-clusters")
        write.assert_not_called()
        self.assertNotIn(pub.DOC_CLUSTERS_REF, document)
        self.assertEqual(document[pub.DOC_CLUSTERS_OVERFLOW], 2)

    def test_the_inflate_bound_is_the_gateways(self):
        source = (Path(__file__).resolve().parents[3] / "a2a" / "gateway" / "resolved_scope.go").read_text()
        self.assertIn("scopeClustersMaxBytes = 16 << 20", source)
        self.assertEqual(pub.LISTING_MAX_JSON_BYTES, 16 << 20)

    def test_the_listings_data_key_is_one_name_on_every_side(self):
        # The publisher writes this key, the operator mounts it as the agent's one item, and the
        # gateway reads it: three literals in three languages and modules (#9775 review). A
        # rename on one side would leave the optional volume empty and every reader with no
        # listing, so each Go side's literal is read from its source here.
        root = Path(__file__).resolve().parents[3]
        for path in ("a2a/gateway/resolved_scope.go", "k8s-operator/internal/controller/platformagent_scope_publisher.go"):
            with self.subTest(path):
                found = re.findall(r'\bscopeClustersDataKey\s*=\s*"([^"]+)"', (root / path).read_text())
                self.assertEqual(found, [pub.CLUSTERS_DATA_KEY], f"{path}: scopeClustersDataKey is not the publisher's key")

    def test_no_listing_object_without_its_name_or_its_map(self):
        for document, name in ((self._document(), None), ({**self._document(), "clusters": {}}, "pa-scope-clusters"),
                               ({**self._document(), "state": pub.STATE_ERROR}, "pa-scope-clusters")):
            with mock.patch.object(pub, "write_listing") as write:
                pub.attach_listing(document, "kube-agents", name)
            write.assert_not_called()
            self.assertNotIn(pub.DOC_CLUSTERS_REF, document)

    def test_main_carries_the_listings_forward_from_the_listing_object(self):
        # The previous document carries no map, only its pointer: the run reads the listings
        # there, so each project's last good probe carries forward.
        listing = pub.encode_listing(self.CLUSTERS)
        ref = {"name": "pa-scope-clusters", "resolvedAt": PREVIOUS_TIME, "sha256": hashlib.sha256(listing).hexdigest()}
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "excludedProjects": [], "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}]}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        scope_file = Path(tmp.name) / "scope.json"
        scope_file.write_text(json.dumps(_scope(folders=["111111111111"])))
        env = {"POD_NAMESPACE": "kube-agents", "KUBEAGENTS_RESOLVED_SCOPE_CONFIGMAP": "pa-resolved-scope",
               "KUBEAGENTS_SCOPE_CLUSTERS_CONFIGMAP": "pa-scope-clusters",
               "KUBEAGENTS_SCOPE_FILE": str(scope_file), "KUBEAGENTS_MANAGEMENT_PROJECT": MANAGEMENT}
        # team-a's probe fails this run, so its entry can only come from the listing object.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]}, probes={"team-a": DENIED_STDERR})
        with mock.patch.dict(pub.os.environ, env, clear=True), \
                mock.patch.object(pub, "read_previous", return_value=(previous, "42", ref)), \
                mock.patch.object(pub, "read_listing", side_effect=lambda ns, name, r: pub.decode_listing(listing, r)) as read, \
                mock.patch.object(pub, "read_listing_bytes", return_value=listing), \
                mock.patch.object(pub, "write_listing") as wrote_listing, \
                mock.patch.object(pub, "write_document") as written, \
                mock.patch.object(pub, "broker_run", broker), \
                mock.patch.object(rec, "log"), mock.patch.object(pub, "log"), mock.patch.object(rec, "COMMAND_RUNNER", None):
            self.assertEqual(pub.main(), pub.EXIT_WRITTEN)
        read.assert_called_once_with("kube-agents", "pa-scope-clusters", ref)
        document = json.loads(written.call_args[0][2])
        self.assertNotIn("clusters", document)
        self.assertEqual(document[pub.DOC_CLUSTERS_REF]["resolvedAt"], document["resolvedAt"])
        listed = pub.decode_listing(wrote_listing.call_args[0][2], document[pub.DOC_CLUSTERS_REF])
        self.assertEqual(listed["team-a"], self.CLUSTERS["team-a"])


    def test_main_carries_forward_from_the_listing_object_not_a_map_left_in_the_document(self):
        # A previous document from before #10680 carries both a map and its pointer: the
        # listing object's entries carry forward, never the document's map.
        listing = pub.encode_listing(self.CLUSTERS)
        ref = {"name": "pa-scope-clusters", "resolvedAt": PREVIOUS_TIME, "sha256": hashlib.sha256(listing).hexdigest()}
        previous = {"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "excludedProjects": [], "projects": [
            {"id": "team-a", "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME}],
            "clusters": {"team-a": {"at": PREVIOUS_TIME, "clusters": [["us-central1", "from-the-document"]]}}}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        scope_file = Path(tmp.name) / "scope.json"
        scope_file.write_text(json.dumps(_scope(folders=["111111111111"])))
        env = {"POD_NAMESPACE": "kube-agents", "KUBEAGENTS_RESOLVED_SCOPE_CONFIGMAP": "pa-resolved-scope",
               "KUBEAGENTS_SCOPE_CLUSTERS_CONFIGMAP": "pa-scope-clusters",
               "KUBEAGENTS_SCOPE_FILE": str(scope_file), "KUBEAGENTS_MANAGEMENT_PROJECT": MANAGEMENT}
        # team-a's probe fails this run, so its entry can only come from the listing object.
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]}, probes={"team-a": DENIED_STDERR})
        with mock.patch.dict(pub.os.environ, env, clear=True), \
                mock.patch.object(pub, "read_previous", return_value=(previous, "42", ref)), \
                mock.patch.object(pub, "read_listing", side_effect=lambda ns, name, r: pub.decode_listing(listing, r)) as read, \
                mock.patch.object(pub, "read_listing_bytes", return_value=listing), \
                mock.patch.object(pub, "write_listing") as wrote_listing, \
                mock.patch.object(pub, "write_document") as written, \
                mock.patch.object(pub, "broker_run", broker), \
                mock.patch.object(rec, "log"), mock.patch.object(pub, "log"), mock.patch.object(rec, "COMMAND_RUNNER", None):
            self.assertEqual(pub.main(), pub.EXIT_WRITTEN)
        read.assert_called_once_with("kube-agents", "pa-scope-clusters", ref)
        document = json.loads(written.call_args[0][2])
        self.assertNotIn("clusters", document)
        self.assertEqual(document[pub.DOC_CLUSTERS_REF]["resolvedAt"], document["resolvedAt"])
        listed = pub.decode_listing(wrote_listing.call_args[0][2], document[pub.DOC_CLUSTERS_REF])
        self.assertEqual(listed["team-a"], self.CLUSTERS["team-a"])


    def _main_with_failing_document_write(self, prior):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        scope_file = Path(tmp.name) / "scope.json"
        scope_file.write_text(json.dumps(_scope(folders=["111111111111"])))
        env = {"POD_NAMESPACE": "kube-agents", "KUBEAGENTS_RESOLVED_SCOPE_CONFIGMAP": "pa-resolved-scope",
               "KUBEAGENTS_SCOPE_CLUSTERS_CONFIGMAP": "pa-scope-clusters",
               "KUBEAGENTS_SCOPE_FILE": str(scope_file), "KUBEAGENTS_MANAGEMENT_PROJECT": MANAGEMENT}
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]})
        conflict = urllib.error.HTTPError("u", 409, "Conflict", {}, None)
        self.addCleanup(conflict.close)
        with mock.patch.dict(pub.os.environ, env, clear=True), \
                mock.patch.object(pub, "read_previous", return_value=(None, "42", None)), \
                mock.patch.object(pub, "read_listing_bytes", return_value=prior), \
                mock.patch.object(pub, "write_listing") as wrote_listing, \
                mock.patch.object(pub, "write_document", side_effect=conflict), \
                mock.patch.object(pub, "broker_run", broker), \
                mock.patch.object(rec, "log"), mock.patch.object(pub, "log"), mock.patch.object(rec, "COMMAND_RUNNER", None):
            self.assertEqual(pub.main(), pub.EXIT_NOT_WRITTEN)
        return [c.args[2] for c in wrote_listing.call_args_list]

    def test_a_failed_document_write_puts_the_previous_listing_back(self):
        # The run wrote its listing, then lost its document write: the published document
        # still points to the previous bytes, so they go back rather than leave a pointer
        # that names bytes no longer stored (#9662 self-review).
        prior = pub.encode_listing(self.CLUSTERS)
        writes = self._main_with_failing_document_write(prior)
        self.assertEqual(len(writes), 2, "this run's listing, then the previous one")
        self.assertNotEqual(writes[0], prior)
        self.assertEqual(writes[1], prior)

    def test_with_no_previous_listing_there_is_nothing_to_put_back(self):
        writes = self._main_with_failing_document_write(None)
        self.assertEqual(len(writes), 1, "only this run's listing; no document pointed anywhere before")


class ListingFixtureTest(unittest.TestCase):
    def test_the_gateways_listing_fixture_is_what_encode_listing_writes(self):
        # a2a/gateway's TestTheGatewayReadsTheListingThePublisherWrites reads this file, so the
        # publisher's format and the gateway's reader are held to the same format.
        clusters = {"team-a": {"at": "2026-12-15T10:00:00Z", "clusters": [["us-central1", "web"], ["europe-west1", "api"]]},
                    "team-b": {"at": "2026-12-15T09:00:00Z", "clusters": []}}
        fixture = Path(__file__).resolve().parents[3] / "a2a" / "gateway" / "testdata" / "scope-clusters-listing.json.gz"
        # The format is what both sides share: gzip of listing_json. The gzip bytes themselves
        # vary with the runtime (Python 3.13 writes OS byte 255 where 3.12 writes 3, and zlib
        # builds may deflate differently), which costs nothing, as every reader checks the
        # digest of the bytes the publisher stored rather than recomputing them.
        self.assertEqual(gzip.decompress(fixture.read_bytes()), pub.listing_json(clusters))
        self.assertEqual(gzip.decompress(pub.encode_listing(clusters)), pub.listing_json(clusters))


class ClustersCompletenessTest(unittest.TestCase):
    """Each `clusters` entry says whether its listing is complete (#10388): gcloud exits 0 on a
    `clusters list` some locations did not answer and names them on stderr. The warning is the
    text the fleet-audit collectors' fixtures carry."""

    setUp = BuildDocumentTest.setUp
    _build = BuildDocumentTest._build
    SILENT = ("WARNING: The following zones did not respond: "
              "[us-central1-b, us-east1]. List results may be incomplete.\n")

    def test_an_incomplete_listing_publishes_its_clusters_as_not_complete(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]}, listings={"team-a": "prod us-central1-a\n"},
                            warnings={"team-a": self.SILENT})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]))
        self.assertEqual(document["clusters"]["team-a"],
                         {"at": document["resolvedAt"], "clusters": [["us-central1-a", "prod"]],
                          "complete": False, "missingLocations": ["us-central1-b", "us-east1"]})
        # The listing answered, so the row is confirmed as before: completeness is the map's.
        self.assertEqual(BuildDocumentTest._rows(document)["team-a"]["outcome"], rec.OUTCOME_OK)

    def test_a_complete_listing_publishes_complete_true_and_no_missing_locations(self):
        broker = FakeBroker(assets={FOLDER_A: ["team-a"]},
                            warnings={"team-a": "WARNING: Accessing a Kubernetes Engine cluster requires kubectl.\n"})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]))
        for project in ("team-a", MANAGEMENT):
            with self.subTest(project):
                self.assertEqual(document["clusters"][project],
                                 {"at": document["resolvedAt"], "clusters": [["us-central1", "prod"]], "complete": True})

    def test_a_carried_entry_keeps_its_completeness_and_an_older_ones_lack_of_it(self):
        entries = {
            "team-a": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]], "complete": False,
                       "missingLocations": ["us-east1-b"]},
            "team-b": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "b"]], "complete": True},
            # Written by a publisher from before #10388: not known complete, and it stays so.
            "team-c": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "c"]]},
        }
        raw = json.dumps({"v": 1, "resolvedAt": PREVIOUS_TIME, "state": "ok", "projects": [
            {"id": p, "via": [FOLDER_A], "outcome": "ok", "confirmedAt": PREVIOUS_TIME} for p in entries]})
        previous = pub.parse_document(raw)
        # As main puts them back from the previous run's listing object.
        previous["clusters"] = pub._clean_clusters(entries)
        self.assertEqual(previous["clusters"], entries)
        broker = FakeBroker(assets={FOLDER_A: list(entries)}, probes={p: DENIED_STDERR for p in entries})
        document = self._build(broker, _scope(folders=[FOLDER_A.split("/")[1]]), previous)
        for project, entry in entries.items():
            with self.subTest(project):
                self.assertEqual(document["clusters"][project], entry)
        self.assertNotIn("complete", document["clusters"]["team-c"])

    def test_malformed_completeness_is_dropped_and_reads_not_known_complete(self):
        base = {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]]}
        for name, extra in {
            "complete not a bool": {"complete": "true"},
            "complete as a number": {"complete": 1},
            "complete with missing locations": {"complete": True, "missingLocations": ["us-east1-b"]},
            "incomplete with no locations key": {"complete": False},
            "locations not a list": {"complete": False, "missingLocations": "us-east1-b"},
            "a location not a string": {"complete": False, "missingLocations": ["us-east1-b", 7]},
            "locations with no complete": {"missingLocations": ["us-east1-b"]},
        }.items():
            with self.subTest(name):
                self.assertEqual(pub._clean_clusters({"p": {**base, **extra}}), {"p": base})
        self.assertEqual(pub._clean_clusters({"p": {**base, "complete": False, "missingLocations": []}}),
                         {"p": {**base, "complete": False, "missingLocations": []}},
                         "incomplete with no location named is still incomplete")

    def test_a_probe_answer_that_does_not_say_is_not_known_complete(self):
        # Only a ClusterListing carries completeness; any other answer writes no `complete`.
        out = pub._clusters_map(["p"], {"p": ([("p", "c", "us-east1")], rec.OUTCOME_OK)}, None, PREVIOUS_TIME)
        self.assertEqual(out, {"p": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "c"]]}})

    CLUSTERS = {"team-a": {"at": PREVIOUS_TIME, "clusters": [["us-east1", "a"]], "complete": False,
                           "missingLocations": ["us-east1-b"]},
                "team-b": {"at": PREVIOUS_TIME, "clusters": [], "complete": True}}

    def test_the_listing_object_round_trips_the_new_keys_under_its_digest(self):
        document = {"v": 1, "resolvedAt": "2026-12-15T10:00:00Z", "memberHash": MEMBER_HASH_VECTOR_HASH,
                    "state": pub.STATE_OK, "excludedProjects": [], "projects": [], "clusters": dict(self.CLUSTERS)}
        with mock.patch.object(pub, "write_listing") as write:
            pub.attach_listing(document, "kube-agents", "pa-scope-clusters")
        data = write.call_args[0][2]
        self.assertEqual(data, pub.encode_listing(self.CLUSTERS))
        self.assertEqual(document[pub.DOC_CLUSTERS_REF]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(pub.decode_listing(data, document[pub.DOC_CLUSTERS_REF]), self.CLUSTERS)
        self.assertEqual(pub._clean_clusters(pub.decode_listing(data, document[pub.DOC_CLUSTERS_REF])), self.CLUSTERS,
                         "main() carries a dropped map from the listing object with its completeness")

    def test_the_size_bounds_count_the_new_keys(self):
        document = {"v": 1, "resolvedAt": "2026-12-15T10:00:00Z", "memberHash": MEMBER_HASH_VECTOR_HASH,
                    "state": pub.STATE_OK, "excludedProjects": [], "projects": [], "clusters": dict(self.CLUSTERS)}
        bare = {p: {k: e[k] for k in ("at", "clusters")} for p, e in self.CLUSTERS.items()}
        # A bound the bare entries fit and the full ones do not: the full ones are what is measured.
        bound = (len(pub.listing_json(bare)) + len(pub.listing_json(self.CLUSTERS))) // 2
        with mock.patch.object(pub, "LISTING_MAX_JSON_BYTES", bound), mock.patch.object(pub, "write_listing") as write, \
                mock.patch.object(pub, "log"):
            pub.attach_listing(document, "kube-agents", "pa-scope-clusters")
        write.assert_not_called()
        self.assertEqual(document[pub.DOC_CLUSTERS_OVERFLOW], 2)
        self.assertNotIn("clusters", document)
