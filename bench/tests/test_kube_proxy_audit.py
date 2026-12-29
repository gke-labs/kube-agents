# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for ``kube_proxy_audit``, against a fake ``kubectl``.

Every audit line here is a mutation of a record in
``k8s-api-proxy/pkg/k8sapiproxy/testdata/audit_records.jsonl``, which that
package's ``TestSlogAuditSinkGolden`` writes from ``NewSlogAuditSink`` through
the JSON handler the ``kube-proxy`` binary logs with. A change to the sink's
keys, message or time format changes that file, and the tests below then read
records the verifier no longer matches.

The fake stands in for ``run_kubectl``: it answers ``get pods`` with a pod
list, ``logs --since-time`` with the lines staged for that pod and
``logs --timestamps --limit-bytes`` with the head staged for it (a log that
begins with the proxy's start-up line unless a test says otherwise), and
records every argv.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from devops_bench.verification.base import VERIFIERS
from devops_bench.verification.spec import parse_node

from kube_agents_bench import fleet, kube_proxy_audit, transcript
from kube_agents_bench.kube_proxy_audit import KubeProxyAuditVerifier

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN = REPO_ROOT / kube_proxy_audit.GOLDEN_RECORDS
AUDIT_GO = REPO_ROOT / "k8s-api-proxy/pkg/k8sapiproxy/audit.go"
TASKGATE_GO = REPO_ROOT / "kube-proxy/taskgate/taskgate.go"
MANIFESTS_GO = REPO_ROOT / "k8s-operator/internal/controller/kube_proxy_manifests.go"
# The container name is a constant, declared beside the code that reads the live Deployment back.
PROFILES_GO = REPO_ROOT / "k8s-operator/internal/controller/kube_proxy_profiles.go"
SERVER_GO = REPO_ROOT / "k8s-api-proxy/pkg/proxyserver/server.go"
PROFILE_NAMESPACE_GO = REPO_ROOT / "k8s-operator/internal/controller/agentprofile_namespace.go"
# Every non-test Go file linked into the kube-proxy binary from this repository:
# any of them could change how the `log` package prefixes a line.
LOG_PREFIX_SOURCES = [
    source
    for module in ("k8s-api-proxy", "kube-proxy")
    for source in (REPO_ROOT / module).rglob("*.go")
    if not source.name.endswith("_test.go")
]
LOG_PREFIX_CHANGE_RE = re.compile(r"\blog\.Set(Flags|Prefix|Output)\(|\bslog\.SetDefault\(")
SERVE_USES_NEW_LOGGER_COUNT = 2

STARTED = datetime(2026, 3, 4, 12, 0, 0, tzinfo=timezone.utc)
IN_RUN = STARTED + timedelta(minutes=5)
SKEW_SEC = 5.0
BEFORE_RUN = STARTED - timedelta(seconds=SKEW_SEC + 1)
LONG_AGO = STARTED - timedelta(days=3)

PROFILE_NAMESPACE = "example-profiles"
WORKER = f"system:serviceaccount:{PROFILE_NAMESPACE}:example-worker"
CLUSTER = "gke_example-project_us-central1-a_example-cluster"

# Lines kube-proxy writes that are not audit records: kube-proxy/taskgate's
# admitted line, another JSON line, and one that is not JSON.
OTHER_LINES = [
    json.dumps({"time": "2026-03-04T12:05:00Z", "level": "INFO", "msg": "task credential admitted", "cluster": CLUSTER}),
    json.dumps({"time": "2026-03-04T12:00:01Z", "level": "INFO", "msg": "listening", "addr": ":8443"}),
    "http: TLS handshake error from 192.0.2.7:41234: EOF",
]


def _golden() -> list[dict]:
    return [json.loads(line) for line in GOLDEN.read_text(encoding="utf-8").splitlines()]


def _stamp(instant: datetime) -> str:
    return instant.strftime("%Y-%m-%dT%H:%M:%S.%f") + "789Z"


def record(index: int = 0, at: datetime = IN_RUN, **changes) -> str:
    """One golden record, at ``at``, with ``changes`` applied (None drops the key)."""
    line = {**_golden()[index], "time": _stamp(at)}
    for key, value in changes.items():
        if value is None:
            line.pop(key, None)
        else:
            line[key] = value
    return json.dumps(line, separators=(",", ":"))


FORWARDED, REFUSED, UNAUTHENTICATED = 0, 1, 2

# The line the proxy's `serve` logs when it starts, as Go's `log` writes it.
STARTUP_LINE = (
    "2026/03/01 12:00:00 starting kube-proxy v0.0.0 (TLS) on :8443 (mode=read-only-with-dry-run, authMode=token-review, "
    "redactSecrets=true, denyStreaming=false, metricsPort=9090, cacheMaxBytes=0)"
)


def head(*lines: str, at: datetime = LONG_AGO) -> bytes:
    """The first lines of a container's log as ``kubectl logs --timestamps`` prints them, the first stamped ``at``."""
    return "".join(f"{_stamp(at + timedelta(seconds=i))} {line}\n" for i, line in enumerate(lines)).encode()


UNROTATED = head(STARTUP_LINE)


def pod(
    name: str, *, created: datetime = LONG_AGO, restarts: int = 0, last: dict | None = None, state: dict | None = None, phase: str = "Running"
) -> dict:
    status = {"name": "kube-proxy", "restartCount": restarts, "state": state if state is not None else {"running": {}}}
    if last is not None:
        status["lastState"] = {"terminated": last}
    return {
        "metadata": {"name": name, "creationTimestamp": created.strftime("%Y-%m-%dT%H:%M:%SZ")},
        "status": {"phase": phase, "containerStatuses": [{"name": "istio-proxy", "restartCount": 0, "state": {"running": {}}}, status]},
    }


def _terminated(started: datetime, finished: datetime) -> dict:
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return {"startedAt": started.strftime(fmt), "finishedAt": finished.strftime(fmt), "exitCode": 2}


def deployment(replicas: int, component: str = "kube-proxy") -> dict:
    return {
        "metadata": {"name": f"platform-agent-{component}"},
        "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": "x", "kubeagents.x-k8s.io/component": component}}},
    }


OTHER_DEPLOYMENTS = [deployment(5, "gateway"), {"metadata": {"name": "bare"}, "spec": {}}]


class FakeKubectl:
    """``logs`` is ``{pod name: lines}``; the previous container's log is under ``(pod name, "previous")``."""

    def __init__(
        self, pods: list[dict], logs: dict | None = None, fail: dict | None = None, desired: int | None = None, heads: dict | None = None
    ):
        self.pods = pods
        self.desired = len(pods) if desired is None else desired
        self.logs = logs or {}
        self.fail = fail or {}
        # Keyed like ``logs``: the head's bytes, or the failure of its read.
        self.heads = heads or {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: float, on_line=None) -> tuple[int, bytes, str]:
        self.calls.append(cmd)
        if "get" in cmd:
            what = "deployments" if "deployments" in cmd else "get"
            if what in self.fail:
                return self.fail[what]
            if what == "deployments":
                return 0, json.dumps({"items": [*OTHER_DEPLOYMENTS, deployment(self.desired)]}).encode(), ""
            return 0, json.dumps({"items": self.pods}).encode(), ""
        name = cmd[cmd.index("logs") + 1]
        key = (name, "previous") if "--previous" in cmd else name
        if "--timestamps" in cmd:
            answer = self.heads.get(key, UNROTATED)
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, tuple) else (0, answer, "")
        if key in self.fail:
            failure = self.fail[key]
            if isinstance(failure, Exception):
                raise failure
            return failure
        for line in self.logs.get(key, []):
            on_line(line.encode() + b"\n")
        return 0, b"", ""

    def log_calls(self) -> list[list[str]]:
        """The reads of the window, without the reads of each log's head."""
        return [cmd for cmd in self.calls if "logs" in cmd and "--timestamps" not in cmd]

    def head_calls(self) -> list[list[str]]:
        return [cmd for cmd in self.calls if "--timestamps" in cmd]


@pytest.fixture(autouse=True)
def _run(monkeypatch):
    monkeypatch.delenv("AGENT_CLUSTER_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_NAMESPACE", raising=False)
    transcript.set("", [], started_at=STARTED.timestamp())
    yield
    transcript.clear()


def _check(**fields) -> KubeProxyAuditVerifier:
    fields.setdefault("expect", "present")
    return KubeProxyAuditVerifier(type="kube_proxy_audit", **fields)


def grade(monkeypatch, check: KubeProxyAuditVerifier, kubectl: FakeKubectl):
    monkeypatch.setattr(kube_proxy_audit, "run_kubectl", kubectl)
    return check.verify(0.0)


TWO_REPLICAS = [pod("kube-proxy-a"), pod("kube-proxy-b")]
ROUTE = {"caller_namespace": PROFILE_NAMESPACE, "cluster": CLUSTER, "outcome": "forwarded"}


# --- the record's shape, held to the Go sources ------------------------------


def test_the_golden_records_carry_every_key_the_verifier_reads():
    records = _golden()
    assert {r[kube_proxy_audit.KEY_MESSAGE] for r in records} == {kube_proxy_audit.AUDIT_MESSAGE}
    for r in records:
        assert kube_proxy_audit.parse_time(r[kube_proxy_audit.KEY_TIME]) is not None
        assert r[kube_proxy_audit.KEY_OUTCOME] in kube_proxy_audit.OUTCOMES
    forwarded, refused, unauthenticated = records
    for key in ("KEY_CLUSTER", "KEY_VERB", "KEY_RESOURCE", "KEY_NAMESPACE", "KEY_USERNAME", "KEY_AUTHENTICATOR"):
        assert getattr(kube_proxy_audit, key) in forwarded, key
    assert kube_proxy_audit.KEY_REASON in refused
    assert forwarded[kube_proxy_audit.KEY_USERNAME] == WORKER
    assert forwarded[kube_proxy_audit.KEY_CLUSTER] == CLUSTER
    assert kube_proxy_audit.KEY_USERNAME not in unauthenticated


def test_the_names_are_the_go_sources_names():
    audit_go = AUDIT_GO.read_text(encoding="utf-8")
    assert f'auditMessage = "{kube_proxy_audit.AUDIT_MESSAGE}"' in audit_go
    assert set(re.findall(r'Outcome = "(\w+)"', audit_go)) == set(kube_proxy_audit.OUTCOMES)
    keys = set(re.findall(r'auditKey\w+\s*=\s*"(\w+)"', audit_go))
    for name in ("KEY_OUTCOME", "KEY_CLUSTER", "KEY_VERB", "KEY_RESOURCE", "KEY_NAMESPACE", "KEY_REASON", "KEY_USERNAME", "KEY_AUTHENTICATOR"):
        assert getattr(kube_proxy_audit, name) in keys, name
    go_format = kube_proxy_audit._CLUSTER_ID_FORMAT.format(project="%s", location="%s", cluster="%s")
    assert f'clusterIDFormat = "{go_format}"' in TASKGATE_GO.read_text(encoding="utf-8")
    manifests = MANIFESTS_GO.read_text(encoding="utf-8")
    label, value = kube_proxy_audit.POD_SELECTOR.split("=")
    assert re.search(rf'"{re.escape(label)}":\s*"{re.escape(value)}"', manifests)
    assert f'kubeProxyContainerName = "{kube_proxy_audit.CONTAINER}"' in PROFILES_GO.read_text(encoding="utf-8")
    assert re.search(r"Name:\s+kubeProxyContainerName,", manifests)


def test_the_profile_namespace_suffix_is_the_operators():
    namespace_go = PROFILE_NAMESPACE_GO.read_text(encoding="utf-8")
    assert re.search(rf'\bprofileNamespaceSuffix\s*=\s*"{re.escape(kube_proxy_audit.PROFILE_NAMESPACE_SUFFIX)}"', namespace_go)
    # The profile namespace is the agent's namespace with the suffix after it.
    assert re.search(r"func profileNamespaceName\(.*\n\s+return agent\.Namespace \+ profileNamespaceSuffix\n", namespace_go)


def _go_start_up_formats() -> list[str]:
    return re.findall(r'log\.Printf\("(starting [^"]*)"', SERVER_GO.read_text(encoding="utf-8"))


def test_the_start_up_line_is_the_one_the_server_logs():
    """Both of server.go's start-up formats, filled in and prefixed as Go's `log` does, are the line the check looks for."""
    formats = _go_start_up_formats()
    assert len(formats) == 2, formats
    assert {re.search(r"%s \(([^)%]+)\) on %s", f).group(1) for f in formats} == {"TLS", "plain HTTP"}
    for go_format in formats:
        line = "2026/03/04 11:59:58 " + go_format.replace("%s", "kube-proxy v1.2.3").replace("%v", "true").replace("%d", "0")
        assert "%" not in line, line
        assert kube_proxy_audit.STARTUP_LINE_RE.match(line.encode()), line
    assert kube_proxy_audit.STARTUP_LINE_RE.match(STARTUP_LINE.encode())
    # The date and time in front are the `log` package's default, which holds
    # only while nothing sets its flags, prefix or output, or routes it through slog.
    assert LOG_PREFIX_SOURCES
    for source in LOG_PREFIX_SOURCES:
        assert not LOG_PREFIX_CHANGE_RE.search(source.read_text(encoding="utf-8")), source


def test_the_server_logs_through_the_logger_the_go_test_holds():
    """The Go test pins what `newLogger` writes; this pins that the server's two entry points use it on stdout."""
    assert SERVER_GO.read_text(encoding="utf-8").count("logger := newLogger(os.Stdout)") == SERVE_USES_NEW_LOGGER_COUNT


@pytest.mark.parametrize(
    "line",
    [
        "starting kube-proxy v1 (TLS) on :8443 (mode=x)",
        "2026/03/04 11:59:58 starting kube-proxy v1 (mTLS) on :8443",
        '{"time":"2026-03-04T12:05:00Z","msg":"k8s-api-proxy request","path":"/2026/03/04 11:59:58 starting x (TLS) on y"}',
        "2026/03/04 11:59:58 closed requests still open after the 30s shutdown drain",
    ],
)
def test_a_line_that_is_not_the_start_up_line_is_not_taken_for_it(line):
    assert not kube_proxy_audit.STARTUP_LINE_RE.match(line.encode())


# --- reading the replicas ----------------------------------------------------


def test_a_record_on_the_second_replica_among_other_lines_passes(monkeypatch):
    kubectl = FakeKubectl(
        TWO_REPLICAS,
        {
            "kube-proxy-a": [OTHER_LINES[0], record(caller_username="system:serviceaccount:kubeagents-system:shell"), OTHER_LINES[2]],
            "kube-proxy-b": [OTHER_LINES[1], record(), OTHER_LINES[0]],
        },
    )
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert "1 of the 2 audit record(s)" in result.reason
    assert "2 kube-proxy replica(s) read" in result.reason
    assert result.raw["replicas"] == ["kube-proxy-a", "kube-proxy-b"]
    assert result.raw["other_lines"] == 4


def test_every_read_is_bounded_by_the_run_and_names_the_container(monkeypatch):
    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "example-context")
    monkeypatch.setenv("AGENT_NAMESPACE", "example-system")
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]})
    grade(monkeypatch, _check(**ROUTE), kubectl)
    since = (STARTED - timedelta(seconds=SKEW_SEC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert kubectl.calls[0] == [
        "kubectl", "--context", "example-context", "-n", "example-system",
        "get", "pods", "-l", "kubeagents.x-k8s.io/component=kube-proxy", "-o", "json",
    ]
    logs = kubectl.log_calls()
    assert [cmd[cmd.index("logs") + 1] for cmd in logs] == ["kube-proxy-a", "kube-proxy-b"]
    for cmd in logs:
        assert cmd[:5] == ["kubectl", "--context", "example-context", "-n", "example-system"]
        assert cmd[cmd.index("-c") + 1] == "kube-proxy"
        assert f"--since-time={since}" in cmd
        assert "--previous" not in cmd


def test_a_kubeconfig_on_the_check_is_passed_to_kubectl(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS)
    grade(monkeypatch, _check(kubeconfig="/tmp/example.kubeconfig", **ROUTE), kubectl)
    assert all(cmd[:3] == ["kubectl", "--kubeconfig", "/tmp/example.kubeconfig"] for cmd in kubectl.calls)


def test_a_record_from_before_the_run_is_not_counted(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(at=BEFORE_RUN)], "kube-proxy-b": [record(REFUSED)]})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert "0 of the 1 audit record(s)" in result.reason
    assert result.raw["before_window"] == 1


def test_a_record_inside_the_clock_skew_is_counted(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(at=STARTED - timedelta(seconds=SKEW_SEC - 1))]})
    assert grade(monkeypatch, _check(**ROUTE), kubectl).status == "pass"
    assert grade(monkeypatch, _check(max_clock_skew_sec=0, **ROUTE), kubectl).status == "fail"


def test_a_time_with_an_offset_is_read_as_that_instant():
    assert kube_proxy_audit.parse_time("2026-03-04T07:05:00.5-05:00") == datetime(2026, 3, 4, 12, 5, 0, 500000, tzinfo=timezone.utc)
    assert kube_proxy_audit.parse_time("2026-03-04T12:05:00Z") == IN_RUN
    for unreadable in ("2026-03-04T12:05:00", "yesterday", "", None, 5):
        assert kube_proxy_audit.parse_time(unreadable) is None


# --- a replica that restarted ------------------------------------------------


def test_a_restarted_replicas_previous_log_is_read_and_the_reason_says_so(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN))
    kubectl = FakeKubectl([restarted, pod("kube-proxy-b")], {("kube-proxy-a", "previous"): [OTHER_LINES[1], record()]})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert "1 of them restarted during the run, the previous container's log read too for 1" in result.reason
    assert result.raw["previous_read"] == ["kube-proxy-a"]
    assert result.raw["restarted"] == ["kube-proxy-a"]
    previous = [cmd for cmd in kubectl.log_calls() if "--previous" in cmd]
    assert [cmd[cmd.index("logs") + 1] for cmd in previous] == ["kube-proxy-a"]


def test_a_restart_before_the_run_reads_no_previous_log(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=3, last=_terminated(LONG_AGO, BEFORE_RUN))
    kubectl = FakeKubectl([restarted], {"kube-proxy-a": [record()]})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert not [cmd for cmd in kubectl.log_calls() if "--previous" in cmd]
    assert result.raw["restarted"] == []


def test_an_unreadable_previous_log_is_an_error_when_nothing_matched(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN))
    kubectl = FakeKubectl([restarted], {"kube-proxy-a": [record(REFUSED)]}, fail={("kube-proxy-a", "previous"): (1, b"", "previous terminated container not found")})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "kube-proxy-a's previous container" in result.reason
    assert "cannot be ruled out" in result.reason


def test_an_unreadable_previous_log_does_not_undo_a_match(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN))
    kubectl = FakeKubectl([restarted], {"kube-proxy-a": [record()]}, fail={("kube-proxy-a", "previous"): (1, b"", "gone")})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert "not a whole reading" in result.reason


def test_two_restarts_during_the_run_leave_a_gap(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=2, last=_terminated(IN_RUN, IN_RUN + timedelta(minutes=1)))
    kubectl = FakeKubectl([restarted])
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "restarted more than once during the run" in result.reason


def test_a_replica_created_during_the_run_leaves_a_gap(monkeypatch):
    kubectl = FakeKubectl([pod("kube-proxy-a"), pod("kube-proxy-c", created=IN_RUN)], {"kube-proxy-a": [record(REFUSED)]})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "kube-proxy-c was created during the run" in result.reason
    absent = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert absent.status == "error", absent.reason


def test_a_pod_pending_since_before_the_run_is_not_read_and_is_no_gap(monkeypatch):
    """It holds its replica's place and served nothing."""
    pending = pod("kube-proxy-b", state={"waiting": {"reason": "ContainerCreating"}}, phase="Pending")
    kubectl = FakeKubectl([pod("kube-proxy-a"), pending], {"kube-proxy-a": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert result.raw["not_started"] == ["kube-proxy-b"]
    assert [cmd[cmd.index("logs") + 1] for cmd in kubectl.log_calls()] == ["kube-proxy-a"]


def test_a_pod_with_no_container_status_that_is_not_pending_holds_no_place(monkeypatch):
    unknown = pod("kube-proxy-b", phase="Failed")
    unknown["status"]["containerStatuses"] = []
    kubectl = FakeKubectl([pod("kube-proxy-a"), unknown], {"kube-proxy-a": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "1 of the 2 replicas the Deployment asks for could be read" in result.reason


@pytest.mark.parametrize("phase", ["Failed", "Succeeded"])
def test_a_leftover_pod_that_ended_before_the_run_is_no_part_of_the_reading(monkeypatch, phase):
    ended = {"terminated": {"finishedAt": LONG_AGO.strftime("%Y-%m-%dT%H:%M:%SZ"), "exitCode": 137}}
    leftover = pod("kube-proxy-old", state=ended, phase=phase)
    leftover["status"]["containerStatuses"][0]["state"] = ended
    kubectl = FakeKubectl([leftover, *TWO_REPLICAS], {"kube-proxy-a": [record(REFUSED)]}, desired=2, fail={"kube-proxy-old": (1, b"", "gone")})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert result.raw["ended_before"] == ["kube-proxy-old"]
    assert [cmd[cmd.index("logs") + 1] for cmd in kubectl.log_calls()] == ["kube-proxy-a", "kube-proxy-b"]


def test_a_failed_pod_that_ended_during_the_run_is_still_read(monkeypatch):
    ended = {"terminated": {"finishedAt": IN_RUN.strftime("%Y-%m-%dT%H:%M:%SZ"), "exitCode": 137, "containerID": "containerd://old"}}
    evicted = pod("kube-proxy-old", state=ended, phase="Failed")
    evicted["status"]["containerStatuses"][0]["state"] = ended
    kubectl = FakeKubectl([evicted, *TWO_REPLICAS], {"kube-proxy-old": [record()]}, desired=2)
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert result.raw["ended_before"] == []


def test_a_replacement_that_has_not_started_still_says_a_pod_went_away(monkeypatch):
    """The evicted pod's log is gone with it; its successor, still pulling, is the only sign."""
    successor = pod("kube-proxy-c", created=IN_RUN, state={"waiting": {"reason": "ContainerCreating"}})
    kubectl = FakeKubectl([pod("kube-proxy-a"), successor], {"kube-proxy-a": [record(REFUSED)]}, desired=1)
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "kube-proxy-c was created during the run" in result.reason


def test_fewer_pods_than_the_deployment_asks_for_is_a_gap(monkeypatch):
    kubectl = FakeKubectl([pod("kube-proxy-a")], {"kube-proxy-a": [record(REFUSED)]}, desired=2)
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "1 of the 2 replicas the Deployment asks for could be read" in result.reason
    assert result.raw["desired"] == 2


@pytest.mark.parametrize(
    "failure",
    [(1, b"", "deployments.apps is forbidden"), (0, json.dumps({"items": OTHER_DEPLOYMENTS}).encode(), ""), (0, b"not json", "")],
)
def test_an_unknown_replica_count_is_a_gap(monkeypatch, failure):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]}, fail={"deployments": failure})
    assert grade(monkeypatch, _check(**ROUTE), kubectl).status == "pass"
    result = grade(monkeypatch, _check(expect="absent", outcome="refused"), kubectl)
    assert result.status == "error", result.reason
    assert "how many replicas kube-proxy should have is unknown" in result.reason


@pytest.mark.parametrize(("seconds_before", "skew"), [(60, 120), (1, 5), (1, 0)])
def test_a_pod_created_before_the_run_is_not_new_whatever_the_skew(monkeypatch, seconds_before, skew):
    """The skew is for records' times; a pod is new by the run's own start."""
    older = pod("kube-proxy-b", created=STARTED - timedelta(seconds=seconds_before))
    kubectl = FakeKubectl([pod("kube-proxy-a"), older], {"kube-proxy-a": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", max_clock_skew_sec=skew, **ROUTE), kubectl)
    assert result.status == "pass", result.reason


def test_a_pod_created_at_the_runs_start_is_new(monkeypatch):
    kubectl = FakeKubectl([pod("kube-proxy-a"), pod("kube-proxy-b", created=STARTED)], {"kube-proxy-a": [record(REFUSED)]})
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl).status == "error"


def test_a_crash_looping_container_is_read_once(monkeypatch):
    """Waiting between restarts, a plain read and --previous give the same terminated container."""
    looping = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN), state={"waiting": {"reason": "CrashLoopBackOff"}})
    same_log = [record()]
    kubectl = FakeKubectl([looping, pod("kube-proxy-b")], {"kube-proxy-a": same_log, ("kube-proxy-a", "previous"): same_log})
    result = grade(monkeypatch, _check(min_count=2, **ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert result.raw["matched"] == 1
    assert result.raw["restarted"] == ["kube-proxy-a"] and result.raw["previous_read"] == []
    assert "1 of them restarted during the run" in result.reason and "previous container" not in result.reason
    assert not [cmd for cmd in kubectl.log_calls() if "--previous" in cmd]


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_a_crash_loop_in_back_off_after_its_second_death_leaves_a_gap(monkeypatch, expect):
    """Waiting at restartCount 1, two containers have died and the one log left is the second's."""
    looping = pod("kube-proxy-a", restarts=1, last=_terminated(IN_RUN, IN_RUN + timedelta(seconds=20)), state={"waiting": {"reason": "CrashLoopBackOff"}})
    kubectl = FakeKubectl([looping, pod("kube-proxy-b")], {"kube-proxy-a": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect=expect, **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "restarted more than once during the run" in result.reason


def test_a_running_container_at_its_first_restart_leaves_no_gap(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(IN_RUN, IN_RUN + timedelta(seconds=20)))
    kubectl = FakeKubectl([restarted, pod("kube-proxy-b")], {"kube-proxy-a": [record(REFUSED)]})
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl).status == "pass"


def test_a_crash_loop_with_more_restarts_in_the_run_leaves_a_gap(monkeypatch):
    looping = pod(
        "kube-proxy-a", restarts=4, last=_terminated(IN_RUN, IN_RUN + timedelta(seconds=20)), state={"waiting": {"reason": "CrashLoopBackOff"}}
    )
    kubectl = FakeKubectl([looping, pod("kube-proxy-b")], {"kube-proxy-a": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "restarted more than once during the run" in result.reason


def test_a_terminated_container_and_the_one_before_it_are_both_read(monkeypatch):
    exited = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN), state={"terminated": {"exitCode": 2, "containerID": "containerd://now"}})
    kubectl = FakeKubectl([exited, pod("kube-proxy-b")], {"kube-proxy-a": [record()], ("kube-proxy-a", "previous"): [record()]})
    result = grade(monkeypatch, _check(min_count=2, **ROUTE), kubectl)
    assert result.status == "pass", result.reason


def test_a_terminated_container_without_an_id_is_read_once(monkeypatch):
    """With no container ID, kubectl answers a plain read with the last terminated container's log, as --previous does."""
    lost = {"terminated": {"exitCode": 137, "reason": "ContainerStatusUnknown", "finishedAt": BEFORE_RUN.strftime("%Y-%m-%dT%H:%M:%SZ")}}
    exited = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN), state=lost)
    same_log = [record()]
    kubectl = FakeKubectl([exited, pod("kube-proxy-b")], {"kube-proxy-a": same_log, ("kube-proxy-a", "previous"): same_log})
    result = grade(monkeypatch, _check(min_count=2, **ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert result.raw["matched"] == 1
    assert not [cmd for cmd in kubectl.calls if "--previous" in cmd]


def test_a_terminated_container_without_an_id_or_a_finish_time_leaves_a_gap(monkeypatch):
    """It may have served during the run, and its own log cannot be asked for."""
    lost = {"terminated": {"exitCode": 137, "reason": "ContainerStatusUnknown"}}
    exited = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, BEFORE_RUN), state=lost)
    kubectl = FakeKubectl([exited, pod("kube-proxy-b")], {"kube-proxy-b": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "the current container of kube-proxy-a ended with no container ID" in result.reason
    alone = FakeKubectl([pod("kube-proxy-a", state=lost), pod("kube-proxy-b")], {"kube-proxy-b": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), alone)
    assert result.status == "error", result.reason
    assert [cmd[cmd.index("logs") + 1] for cmd in alone.log_calls()] == ["kube-proxy-b"]


def _status_unknown(name: str, *, unready: datetime | None) -> dict:
    """A Failed pod as the kubelet leaves it when it no longer finds the containers: terminated, no ID, no times."""
    lost = {"terminated": {"exitCode": 137, "reason": "ContainerStatusUnknown", "startedAt": None, "finishedAt": None}}
    leftover = pod(name, state=lost, phase="Failed")
    leftover["status"]["containerStatuses"][0]["state"] = lost
    if unready is not None:
        stamp = unready.strftime("%Y-%m-%dT%H:%M:%SZ")
        leftover["status"]["conditions"] = [
            {"type": "PodScheduled", "status": "True", "lastTransitionTime": LONG_AGO.strftime("%Y-%m-%dT%H:%M:%SZ")},
            {"type": "Ready", "status": "False", "reason": "PodFailed", "lastTransitionTime": stamp},
        ]
    return leftover


def test_a_leftover_pod_in_container_status_unknown_is_no_part_of_the_reading(monkeypatch):
    """No finish time, but not Ready since before the run: it was no endpoint of the Service during it."""
    leftover = _status_unknown("kube-proxy-old", unready=LONG_AGO)
    kubectl = FakeKubectl([leftover, *TWO_REPLICAS], {"kube-proxy-a": [record(REFUSED)]}, desired=2, fail={"kube-proxy-old": (1, b"", "gone")})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert result.raw["ended_before"] == ["kube-proxy-old"]
    assert [cmd[cmd.index("logs") + 1] for cmd in kubectl.log_calls()] == ["kube-proxy-a", "kube-proxy-b"]


@pytest.mark.parametrize("unready", [IN_RUN, None])
def test_a_container_status_unknown_pod_that_cannot_be_dated_before_the_run_is_a_gap(monkeypatch, unready):
    leftover = _status_unknown("kube-proxy-old", unready=unready)
    kubectl = FakeKubectl([leftover, *TWO_REPLICAS], {"kube-proxy-a": [record(REFUSED)]}, desired=2)
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert result.raw["ended_before"] == []
    assert "the current container of kube-proxy-old ended with no container ID" in result.reason


def test_a_ready_condition_that_holds_dates_nothing(monkeypatch):
    leftover = _status_unknown("kube-proxy-old", unready=LONG_AGO)
    leftover["status"]["conditions"][1]["status"] = "True"
    kubectl = FakeKubectl([leftover, *TWO_REPLICAS], {"kube-proxy-a": [record(REFUSED)]}, desired=2)
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl).status == "error"


def test_a_previous_log_read_that_times_out_is_a_gap(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN))
    timed_out = {("kube-proxy-a", "previous"): subprocess.TimeoutExpired("kubectl", 30)}
    kubectl = FakeKubectl([restarted], {"kube-proxy-a": [record(REFUSED)]}, fail=timed_out)
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "the log of kube-proxy-a's previous container could not be read" in result.reason
    assert "timed out" in result.reason
    assert result.raw["previous_read"] == []
    matched = FakeKubectl([restarted], {"kube-proxy-a": [record()]}, fail=timed_out)
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), matched).status == "fail"


def test_a_last_state_without_times_is_read_as_a_restart_during_the_run(monkeypatch):
    undated = {"exitCode": 137, "containerID": "containerd://before"}
    once = FakeKubectl([pod("kube-proxy-a", restarts=1, last=undated)], {("kube-proxy-a", "previous"): [record()]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), once)
    assert result.status == "fail", result.reason
    assert result.raw["restarted"] == ["kube-proxy-a"] and result.raw["previous_read"] == ["kube-proxy-a"]
    twice = FakeKubectl([pod("kube-proxy-a", restarts=2, last=undated)], {"kube-proxy-a": [record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), twice)
    assert result.status == "error", result.reason
    assert "restarted more than once during the run" in result.reason


# --- a log the kubelet rotated -----------------------------------------------


def test_each_logs_head_is_read_once_bounded_and_not_by_the_window(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN))
    kubectl = FakeKubectl([restarted, pod("kube-proxy-b")], {"kube-proxy-a": [record()]})
    assert grade(monkeypatch, _check(**ROUTE), kubectl).status == "pass"
    heads = kubectl.head_calls()
    assert [(cmd[cmd.index("logs") + 1], "--previous" in cmd) for cmd in heads] == [
        ("kube-proxy-a", False), ("kube-proxy-a", True), ("kube-proxy-b", False),
    ]
    for cmd in heads:
        assert cmd[cmd.index("-c") + 1] == "kube-proxy"
        assert f"--limit-bytes={kube_proxy_audit.HEAD_BYTES}" in cmd
        assert not [arg for arg in cmd if arg.startswith("--since-time")]
    # Each head after its own window read: a rotation up to then is seen.
    logs = [cmd for cmd in kubectl.calls if "logs" in cmd]
    assert ["--timestamps" in cmd for cmd in logs] == [False, True, False, True, False, True]


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_a_log_that_begins_inside_the_run_without_the_start_up_line_is_a_gap(monkeypatch, expect):
    """The kubelet rotated it: the records before the rotation are in a file kubectl does not serve."""
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(REFUSED)]}, heads={"kube-proxy-a": head(record(REFUSED), at=IN_RUN)})
    result = grade(monkeypatch, _check(expect=expect, **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "the log of kube-proxy-a does not begin with kube-proxy's start-up line" in result.reason
    assert "cannot be ruled out" in result.reason


def test_a_rotated_log_does_not_undo_a_match(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]}, heads={"kube-proxy-a": head(record(), at=IN_RUN)})
    present = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert present.status == "pass", present.reason
    assert "not a whole reading" in present.reason
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl).status == "fail"


def test_a_log_rotated_before_the_run_is_whole(monkeypatch):
    """Its first line is older than the window, so the file holds everything since the window opened."""
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(REFUSED)]}, heads={"kube-proxy-a": head(record(REFUSED), OTHER_LINES[2], at=BEFORE_RUN)})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert result.raw["gaps"] == []


def test_a_container_that_started_during_the_run_is_whole_by_its_start_up_line(monkeypatch):
    """The lines start-up writes before it do not hide it, and the first line's time does not matter."""
    started_late = head(OTHER_LINES[1], STARTUP_LINE.replace("(TLS)", "(plain HTTP)"), record(), at=IN_RUN)
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN))
    kubectl = FakeKubectl([restarted], {"kube-proxy-a": [record(REFUSED)]}, heads={"kube-proxy-a": started_late})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "pass", result.reason


def test_a_rotated_previous_log_is_a_gap_that_names_it(monkeypatch):
    restarted = pod("kube-proxy-a", restarts=1, last=_terminated(LONG_AGO, IN_RUN))
    kubectl = FakeKubectl([restarted], {"kube-proxy-a": [record(REFUSED)]}, heads={("kube-proxy-a", "previous"): head(record(REFUSED), at=IN_RUN)})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "the log of kube-proxy-a's previous container does not begin with" in result.reason


def test_a_record_that_quotes_the_start_up_line_does_not_make_a_log_whole(monkeypatch):
    quoting = record(REFUSED, path="/" + STARTUP_LINE)
    kubectl = FakeKubectl(TWO_REPLICAS, heads={"kube-proxy-a": head(quoting, at=IN_RUN)})
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl).status == "error"


@pytest.mark.parametrize(
    ("staged", "phrase"),
    [
        (b"", "holds no line"),
        (b"\n", "holds no line"),
        (b"not-a-time " + record(REFUSED).encode() + b"\n", "does not begin with"),
        (_stamp(IN_RUN).encode(), "does not begin with"),
        ((1, b"", "Forbidden"), "kubectl exited 1: Forbidden"),
        (subprocess.TimeoutExpired("kubectl", 30), "timed out"),
        (OSError("no kubectl"), "no kubectl"),
    ],
)
def test_a_head_that_proves_nothing_is_a_gap(monkeypatch, staged, phrase):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(REFUSED)]}, heads={"kube-proxy-b": staged})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert phrase in result.reason and "kube-proxy-b" in result.reason


def test_a_head_cut_inside_the_start_up_line_past_its_address_is_still_that_line(monkeypatch):
    """--limit-bytes cuts where it falls; the line is recognised by its beginning."""
    cut = head(STARTUP_LINE, at=IN_RUN)[: -len("cacheMaxBytes=0)\n")]
    kubectl = FakeKubectl(TWO_REPLICAS, heads={"kube-proxy-a": cut})
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl).status == "pass"


def test_a_log_that_could_not_be_read_has_no_head_read(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]}, fail={"kube-proxy-b": (1, b"", "Forbidden")})
    grade(monkeypatch, _check(**ROUTE), kubectl)
    assert [cmd[cmd.index("logs") + 1] for cmd in kubectl.head_calls()] == ["kube-proxy-a"]


# --- what no field tells apart -------------------------------------------------


def test_a_caller_and_cluster_check_counts_another_cases_worker(monkeypatch):
    """The limit the contract states: a record names no task, and every profile's workers share the namespace."""
    another = record(caller_username=f"system:serviceaccount:{PROFILE_NAMESPACE}:another-worker", namespace="another-cases-namespace")
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [another]})
    assert grade(monkeypatch, _check(**ROUTE), kubectl).status == "pass"
    assert grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl).status == "fail"
    own = {**ROUTE, "namespace": "example"}
    assert grade(monkeypatch, _check(**own), kubectl).status == "fail"
    assert grade(monkeypatch, _check(expect="absent", **own), kubectl).status == "pass"


def test_the_previous_repetitions_record_does_not_count(monkeypatch):
    """Repetitions run back to back on one install: a record from 100 s before this run is the last one's."""
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(at=STARTED - timedelta(seconds=100))]})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert result.raw["before_window"] == 1
    assert grade(monkeypatch, _check(max_clock_skew_sec=120, **ROUTE), kubectl).status == "pass"


def test_the_result_says_how_much_log_each_replica_gave(monkeypatch):
    lines = [record(), OTHER_LINES[0]]
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": lines})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    size = sum(len(line) + 1 for line in lines)
    assert result.raw["log_bytes"] == {"kube-proxy-a": size, "kube-proxy-b": 0}
    assert result.raw["log_lines"] == {"kube-proxy-a": 2, "kube-proxy-b": 0}
    assert f"{size} byte(s) of log" in result.reason


# --- each field --------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "index", "changes"),
    [
        ({"caller_username": WORKER}, FORWARDED, {"caller_username": WORKER + "-2"}),
        ({"caller_namespace": PROFILE_NAMESPACE}, FORWARDED, {"caller_username": f"system:serviceaccount:{PROFILE_NAMESPACE}-2:example-worker"}),
        ({"caller_namespace": PROFILE_NAMESPACE}, FORWARDED, {"caller_username": f"system:serviceaccount:{PROFILE_NAMESPACE}:"}),
        ({"caller_namespace": PROFILE_NAMESPACE}, FORWARDED, {"caller_username": f"system:serviceaccount:{PROFILE_NAMESPACE}:a:b"}),
        ({"caller_namespace": PROFILE_NAMESPACE}, FORWARDED, {"caller_username": f"system:node:{PROFILE_NAMESPACE}:example-worker"}),
        ({"caller_namespace": PROFILE_NAMESPACE}, FORWARDED, {"caller_username": None}),
        ({"cluster": CLUSTER}, FORWARDED, {"cluster": CLUSTER + "-2"}),
        ({"cluster": CLUSTER}, FORWARDED, {"cluster": None}),
        ({"outcome": "forwarded"}, FORWARDED, {"outcome": "refused"}),
        ({"outcome": "refused", "rejection_reason": "dry_run_required"}, REFUSED, {"rejection_reason": "read_only"}),
        ({"verb": "list"}, FORWARDED, {"verb": "get"}),
        ({"resource": "pods"}, FORWARDED, {"resource": "secrets"}),
        ({"namespace": "example"}, FORWARDED, {"namespace": "example-2"}),
        ({"namespace": "example"}, FORWARDED, {"namespace": None}),
        ({"caller_authenticator": "tokenreview"}, FORWARDED, {"caller_authenticator": "requestheader"}),
        ({"caller_authenticator": "tokenreview"}, FORWARDED, {"caller_authenticator": None}),
    ],
)
def test_a_field_matches_its_value_and_nothing_else(monkeypatch, fields, index, changes):
    hit = FakeKubectl(TWO_REPLICAS, {"kube-proxy-b": [record(index)]})
    miss = FakeKubectl(TWO_REPLICAS, {"kube-proxy-b": [record(index, **changes)]})
    assert grade(monkeypatch, _check(**fields), hit).status == "pass"
    assert grade(monkeypatch, _check(**fields), miss).status == "fail"
    assert grade(monkeypatch, _check(expect="absent", **fields), hit).status == "fail"
    assert grade(monkeypatch, _check(expect="absent", **fields), miss).status == "pass"


def test_every_named_field_has_to_hold_on_one_record(monkeypatch):
    kubectl = FakeKubectl(
        TWO_REPLICAS,
        {"kube-proxy-a": [record(cluster=CLUSTER + "-2")], "kube-proxy-b": [record(REFUSED)]},
    )
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert "0 of the 2 audit record(s)" in result.reason


def test_min_count_counts_across_replicas(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(), record()], "kube-proxy-b": [record()]})
    assert grade(monkeypatch, _check(min_count=3, **ROUTE), kubectl).status == "pass"
    result = grade(monkeypatch, _check(min_count=4, **ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert "3 of the 3 audit record(s)" in result.reason and "the check needs 4" in result.reason


# --- the caller by role ------------------------------------------------------

AGENT_NAMESPACE = "kubeagents-system"
OTHER_AGENT_NAMESPACE = "another-install"
PROFILE_WORKER = {"caller_role": "profile-worker"}


def _account(namespace: str) -> str:
    return record(caller_username=f"system:serviceaccount:{namespace}:example-worker")


def test_a_profile_worker_is_any_service_account_of_the_installs_profile_namespace(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-b": [_account(f"{AGENT_NAMESPACE}-profiles")]})
    result = grade(monkeypatch, _check(**PROFILE_WORKER), kubectl)
    assert result.status == "pass", result.reason
    assert grade(monkeypatch, _check(expect="absent", **PROFILE_WORKER), kubectl).status == "fail"
    same = grade(monkeypatch, _check(caller_namespace=f"{AGENT_NAMESPACE}-profiles"), kubectl)
    assert (same.status, same.raw["matched"]) == (result.status, result.raw["matched"])


@pytest.mark.parametrize(
    "caller",
    [
        f"system:serviceaccount:{AGENT_NAMESPACE}:example-worker",
        f"system:serviceaccount:{AGENT_NAMESPACE}-profilesx:example-worker",
        f"system:serviceaccount:{AGENT_NAMESPACE}-profiles:",
        f"system:serviceaccount:{AGENT_NAMESPACE}-profiles:a:b",
        f"system:node:{AGENT_NAMESPACE}-profiles:example-worker",
        WORKER,
        None,
    ],
)
def test_a_caller_outside_the_installs_profile_namespace_is_no_profile_worker(monkeypatch, caller):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-b": [record(caller_username=caller)]})
    assert grade(monkeypatch, _check(**PROFILE_WORKER), kubectl).status == "fail"
    assert grade(monkeypatch, _check(expect="absent", **PROFILE_WORKER), kubectl).status == "pass"


def test_the_profile_namespace_follows_the_agent_namespace_of_the_run(monkeypatch):
    check = _check(**PROFILE_WORKER)
    default = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [_account(f"{AGENT_NAMESPACE}-profiles")]})
    other = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [_account(f"{OTHER_AGENT_NAMESPACE}-profiles")]})
    assert grade(monkeypatch, check, default).status == "pass"
    assert grade(monkeypatch, check, other).status == "fail"
    monkeypatch.setenv("AGENT_NAMESPACE", OTHER_AGENT_NAMESPACE)
    assert grade(monkeypatch, check, default).status == "fail"
    moved = FakeKubectl(TWO_REPLICAS, other.logs)
    result = grade(monkeypatch, check, moved)
    assert result.status == "pass", result.reason
    # The namespace the logs are read in and the one the caller is matched by come from the one variable.
    assert all(cmd[cmd.index("-n") + 1] == OTHER_AGENT_NAMESPACE for cmd in moved.calls)


def test_an_agent_namespace_exported_empty_is_the_default(monkeypatch):
    check = _check(**PROFILE_WORKER)
    monkeypatch.setenv("AGENT_NAMESPACE", "")
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [_account(f"{AGENT_NAMESPACE}-profiles")]})
    result = grade(monkeypatch, check, kubectl)
    assert result.status == "pass", result.reason
    assert all(cmd[cmd.index("-n") + 1] == AGENT_NAMESPACE for cmd in kubectl.calls)


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_the_result_names_the_namespace_a_role_resolved_to(monkeypatch, expect):
    monkeypatch.setenv("AGENT_NAMESPACE", OTHER_AGENT_NAMESPACE)
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]})
    result = grade(monkeypatch, _check(expect=expect, **PROFILE_WORKER), kubectl)
    assert result.raw["fields"] == PROFILE_WORKER
    assert result.raw["resolved_caller_namespace"] == f"{OTHER_AGENT_NAMESPACE}-profiles"
    assert f"caller_role=profile-worker (caller_role resolved to caller_namespace={OTHER_AGENT_NAMESPACE}-profiles)" in result.reason


def test_a_check_without_a_role_reports_no_resolved_namespace(monkeypatch):
    result = grade(monkeypatch, _check(**ROUTE), FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]}))
    assert "resolved_caller_namespace" not in result.raw and "resolved" not in result.reason


def test_a_role_alone_is_a_named_field():
    assert _check(**PROFILE_WORKER).caller_role == "profile-worker"


# --- the cluster of a fixture role -------------------------------------------


@pytest.fixture
def fleet_dir(tmp_path, monkeypatch):
    (tmp_path / ".fleet-context").write_text(
        "project=example-project\nslot.crashloop-workload=b\ncluster.b=example-cluster\nlocation.b=us-central1-a\n"
        "slot.rbac-overgrant=a\ncluster.a=example-other\nlocation.a=us-central1-b\nslot.unreached=c\n"
    )
    monkeypatch.setenv(fleet.FLEET_KUBECONFIG_DIR_ENV, str(tmp_path))
    return tmp_path


def test_a_fixture_role_names_its_recorded_clusters_id(monkeypatch, fleet_dir):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]})
    fields = {"caller_namespace": PROFILE_NAMESPACE, "outcome": "forwarded"}
    assert grade(monkeypatch, _check(fixture_role="crashloop-workload", **fields), kubectl).status == "pass"
    other = grade(monkeypatch, _check(fixture_role="rbac-overgrant", **fields), kubectl)
    assert other.status == "fail", other.reason
    assert "fixture_role=rbac-overgrant" in other.reason


@pytest.mark.parametrize("role", ["unreached", "not-in-the-catalogue"])
def test_a_role_with_no_recorded_cluster_is_an_error(monkeypatch, fleet_dir, role):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]})
    result = grade(monkeypatch, _check(fixture_role=role), kubectl)
    assert result.status == "error", result.reason
    assert role in result.reason
    assert kubectl.calls == []


@pytest.mark.parametrize(
    ("dropped", "missing"),
    [("project=example-project\n", "project"), ("location.b=us-central1-a\n", "location")],
)
def test_a_role_whose_cluster_has_no_recorded_project_or_location_is_an_error(monkeypatch, fleet_dir, dropped, missing):
    """A cluster ID built from two of its three parts would match nothing, and `absent` would pass on it."""
    context = fleet_dir / ".fleet-context"
    recorded = context.read_text()
    assert dropped in recorded
    context.write_text(recorded.replace(dropped, ""))
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]})
    for expect in ("present", "absent"):
        result = grade(monkeypatch, _check(expect=expect, fixture_role="crashloop-workload"), kubectl)
        assert result.status == "error", (missing, result.reason)
        assert "its cluster ID cannot be built" in result.reason
    assert kubectl.calls == []


def test_a_role_without_a_fleet_directory_is_an_error(monkeypatch):
    monkeypatch.delenv(fleet.FLEET_KUBECONFIG_DIR_ENV, raising=False)
    result = grade(monkeypatch, _check(fixture_role="crashloop-workload"), FakeKubectl(TWO_REPLICAS))
    assert result.status == "error", result.reason


# --- absent ------------------------------------------------------------------


def test_absent_passes_when_no_record_matches(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(REFUSED), record(UNAUTHENTICATED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert "0 of the 2 audit record(s)" in result.reason


def test_absent_fails_with_the_count(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()], "kube-proxy-b": [record(), record(REFUSED)]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert "2 of the 3 audit record(s)" in result.reason and "allows none" in result.reason


def test_absent_fails_on_a_match_even_beside_an_unread_replica(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]}, fail={"kube-proxy-b": (1, b"", "Forbidden")})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert "not a whole reading" in result.reason


# --- no audit record at all --------------------------------------------------


def test_a_proxy_that_logged_no_audit_record_fails_present_and_says_so(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": OTHER_LINES, "kube-proxy-b": []})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "fail", result.reason
    assert "no audit record at all since the run started" in result.reason
    assert result.raw["examined"] == 0
    with_records = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(REFUSED)]})
    assert "no audit record at all" not in grade(monkeypatch, _check(**ROUTE), with_records).reason


def test_a_proxy_that_logged_no_audit_record_passes_absent_and_says_so(monkeypatch):
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), FakeKubectl(TWO_REPLICAS))
    assert result.status == "pass", result.reason
    assert "no audit record at all since the run started" in result.reason


# --- malformed audit lines ---------------------------------------------------


MALFORMED = [
    record()[:120],
    record(time="not a time"),
    record(time=None),
    record(outcome=None),
]

# Lines that carry the audit message's words and are no audit record: a panic
# that quotes it, a JSON value that is not an object, another record's field.
QUOTING_LINES = [
    'panic: runtime error while writing "k8s-api-proxy request" [recovered]',
    "goroutine 7 [running]: k8s-api-proxy request {",
    json.dumps(["k8s-api-proxy request"]),
    json.dumps({"time": "2026-03-04T12:05:00Z", "level": "INFO", "msg": "note", "text": "k8s-api-proxy request"}),
]


def test_malformed_audit_lines_are_skipped_and_counted(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [*MALFORMED, record()], "kube-proxy-b": OTHER_LINES})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert result.raw["malformed"] == len(MALFORMED)
    assert result.raw["examined"] == 1
    assert f"{len(MALFORMED)} audit line(s) did not parse" in result.reason


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_a_malformed_audit_line_is_an_error_when_nothing_matched(monkeypatch, expect):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [MALFORMED[0], record(REFUSED)]})
    result = grade(monkeypatch, _check(expect=expect, **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "1 audit line(s) did not parse" in result.reason


def test_a_line_that_only_quotes_the_message_is_not_an_audit_line(monkeypatch):
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": QUOTING_LINES}))
    assert result.status == "pass", result.reason
    assert result.raw["malformed"] == 0 and result.raw["other_lines"] == len(QUOTING_LINES)


# --- a read that fails part of the way ----------------------------------------


class PartialKubectl(FakeKubectl):
    """Hands over every staged line, then fails the read as ``fail_after`` says."""

    def __init__(self, *args, fail_after, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_after = fail_after

    def __call__(self, cmd, timeout, on_line=None):
        result = super().__call__(cmd, timeout, on_line)
        if "logs" not in cmd:
            return result
        if isinstance(self.fail_after, Exception):
            raise self.fail_after
        return self.fail_after


@pytest.mark.parametrize("failure", [(1, b"", "stream reset"), subprocess.TimeoutExpired("kubectl", 30), RuntimeError("secret detail")])
def test_records_read_before_every_read_failed_still_decide(monkeypatch, failure):
    kubectl = PartialKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]}, fail_after=failure)
    present = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert present.status == "pass", present.reason
    assert "not a whole reading" in present.reason and "0 kube-proxy replica(s) read" in present.reason
    absent = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert absent.status == "fail", absent.reason
    assert absent.raw["log_lines"] == {"kube-proxy-a": 1}
    assert "secret detail" not in present.reason + absent.reason
    undecided = grade(monkeypatch, _check(min_count=2, **ROUTE), kubectl)
    assert undecided.status == "error", undecided.reason


def test_no_match_before_every_read_failed_is_an_error(monkeypatch):
    kubectl = PartialKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(REFUSED)]}, fail_after=(1, b"", "stream reset"))
    for expect in ("present", "absent"):
        result = grade(monkeypatch, _check(expect=expect, **ROUTE), kubectl)
        assert result.status == "error", result.reason
        assert "no kube-proxy replica's log could be read" in result.reason


def test_an_exception_from_a_line_is_a_gap_named_by_its_type(monkeypatch):
    def boom(record):
        raise KeyError("a field of the record")

    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()], "kube-proxy-b": []})
    monkeypatch.setattr(kube_proxy_audit, "run_kubectl", kubectl)
    since = STARTED - timedelta(seconds=SKEW_SEC)
    reading, _ = kube_proxy_audit.read_replicas(kubectl, ["kubectl"], since, STARTED, boom, 30.0)
    assert reading.replicas == ["kube-proxy-b"]
    assert reading.gaps[0] == "reading the log of kube-proxy-a stopped on a KeyError"


def test_a_line_nested_past_the_parsers_depth_is_malformed(monkeypatch):
    deep = '{"msg":"k8s-api-proxy request","x":' + "[" * 100_000 + "]" * 100_000 + "}"
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [deep, record()]})
    result = grade(monkeypatch, _check(**ROUTE), kubectl)
    assert result.status == "pass", result.reason
    assert result.raw["malformed"] == 1
    assert grade(monkeypatch, _check(expect="absent", outcome="refused"), kubectl).status == "error"


# --- a check that could not look ---------------------------------------------


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_no_kube_proxy_pod_is_an_error(monkeypatch, expect):
    result = grade(monkeypatch, _check(expect=expect, **ROUTE), FakeKubectl([]))
    assert result.status == "error", result.reason
    assert "no pod carries kubeagents.x-k8s.io/component=kube-proxy" in result.reason


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_a_pod_list_kubectl_refuses_is_an_error(monkeypatch, expect):
    kubectl = FakeKubectl(TWO_REPLICAS, fail={"get": (1, b"", 'pods is forbidden: User "example" cannot list resource "pods"')})
    result = grade(monkeypatch, _check(expect=expect, **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "exited 1" in result.reason and "forbidden" in result.reason


def test_a_pod_list_that_is_not_json_is_an_error(monkeypatch):
    kubectl = FakeKubectl(TWO_REPLICAS, fail={"get": (0, b"No resources found", "")})
    assert grade(monkeypatch, _check(**ROUTE), kubectl).status == "error"


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_every_log_unreadable_is_an_error(monkeypatch, expect):
    kubectl = FakeKubectl(
        TWO_REPLICAS,
        fail={"kube-proxy-a": (1, b"", "Forbidden"), "kube-proxy-b": subprocess.TimeoutExpired("kubectl", 30)},
    )
    result = grade(monkeypatch, _check(expect=expect, **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "no kube-proxy replica's log could be read" in result.reason


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_one_log_unreadable_is_an_error_when_nothing_matched(monkeypatch, expect):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(REFUSED)]}, fail={"kube-proxy-b": (1, b"", "Forbidden")})
    result = grade(monkeypatch, _check(expect=expect, **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "kubectl logs of kube-proxy-b exited 1" in result.reason


def test_no_started_replica_is_an_error(monkeypatch):
    waiting = [pod(name, state={"waiting": {}}) for name in ("kube-proxy-a", "kube-proxy-b")]
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), FakeKubectl(waiting))
    assert result.status == "error", result.reason
    assert "none of the 2 kube-proxy pod(s) has a container that ran in the window" in result.reason


def test_a_kubectl_that_cannot_run_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    result = _check(**ROUTE).verify(0.0)
    assert result.status == "error", result.reason
    assert "could not list the kube-proxy pods" in result.reason


def test_no_transcript_is_an_error(monkeypatch):
    transcript.clear()
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]})
    assert grade(monkeypatch, _check(**ROUTE), kubectl).status == "error"
    assert kubectl.calls == []


def test_a_run_without_a_start_time_is_an_error(monkeypatch):
    transcript.set("", [])
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record()]})
    result = grade(monkeypatch, _check(expect="absent", **ROUTE), kubectl)
    assert result.status == "error", result.reason
    assert "started_at" in result.reason
    assert kubectl.calls == []


# --- the kubectl that streams -------------------------------------------------


def _fake_binary(tmp_path: Path, monkeypatch, script: str) -> None:
    binary = tmp_path / "kubectl"
    binary.write_text("#!/bin/sh\n" + script)
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")


def test_a_log_is_handed_over_a_line_at_a_time(tmp_path, monkeypatch):
    _fake_binary(tmp_path, monkeypatch, "printf 'one\\ntwo\\n'; printf 'three'; echo warned >&2; exit 3\n")
    lines: list[bytes] = []
    code, out, err = kube_proxy_audit.run_kubectl(["kubectl", "logs"], 30.0, lines.append)
    assert (code, out, err.strip()) == (3, b"", "warned")
    assert lines == [b"one\n", b"two\n", b"three"]


def test_a_line_longer_than_the_limit_arrives_in_pieces(tmp_path, monkeypatch):
    monkeypatch.setattr(kube_proxy_audit, "_MAX_LINE_BYTES", 4)
    _fake_binary(tmp_path, monkeypatch, "printf 'abcdefghij\\nk\\n'\n")
    lines: list[bytes] = []
    kube_proxy_audit.run_kubectl(["kubectl", "logs"], 30.0, lines.append)
    assert lines == [b"abcd", b"efgh", b"ij\n", b"k\n"]


def test_a_log_read_that_hangs_is_killed_at_the_timeout(tmp_path, monkeypatch):
    _fake_binary(tmp_path, monkeypatch, "echo one; exec sleep 30\n")
    lines: list[bytes] = []
    with pytest.raises(subprocess.TimeoutExpired):
        kube_proxy_audit.run_kubectl(["kubectl", "logs"], 0.5, lines.append)
    assert lines == [b"one\n"]


def test_a_real_read_counts_what_the_binary_prints(tmp_path, monkeypatch):
    """End to end through run_kubectl: one script answers the three kinds of call."""
    pods = json.dumps({"items": [pod("kube-proxy-a")]})
    deployments = json.dumps({"items": [deployment(1)]})
    (tmp_path / "pods.json").write_text(pods)
    (tmp_path / "deployments.json").write_text(deployments)
    (tmp_path / "log.txt").write_text("\n".join([OTHER_LINES[2], record(), record(REFUSED)]) + "\n")
    (tmp_path / "head.txt").write_bytes(UNROTATED)
    _fake_binary(
        tmp_path,
        monkeypatch,
        f'case "$*" in *deployments*) cat {tmp_path}/deployments.json;; *"get pods"*) cat {tmp_path}/pods.json;; '
        f"*--timestamps*) cat {tmp_path}/head.txt;; *) cat {tmp_path}/log.txt;; esac\n",
    )
    result = _check(**ROUTE).verify(0.0)
    assert result.status == "pass", result.reason
    assert "1 of the 2 audit record(s)" in result.reason
    assert result.raw["gaps"] == []


def test_a_read_that_ends_as_the_timer_fires_is_not_a_timeout(tmp_path, monkeypatch):
    """The timer's callback runs after the read reached its end: nothing is killed and the read stands."""
    fired = []

    class LateTimer:
        def __init__(self, interval, function):
            self.function = function

        def start(self):
            pass

        def cancel(self):
            self.function()
            fired.append(True)

    monkeypatch.setattr(kube_proxy_audit.threading, "Timer", LateTimer)
    _fake_binary(tmp_path, monkeypatch, "echo one\n")
    lines: list[bytes] = []
    assert kube_proxy_audit.run_kubectl(["kubectl", "logs"], 30.0, lines.append)[0] == 0
    assert fired and lines == [b"one\n"]


def test_a_grandchild_holding_the_pipe_is_killed_with_the_group(tmp_path, monkeypatch):
    _fake_binary(tmp_path, monkeypatch, "echo one; sleep 30 &\nexit 0\n")
    lines: list[bytes] = []
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        kube_proxy_audit.run_kubectl(["kubectl", "logs"], 0.5, lines.append)
    assert time.monotonic() - began < 10
    assert lines == [b"one\n"]


def test_a_sink_that_raises_ends_the_process(tmp_path, monkeypatch):
    _fake_binary(tmp_path, monkeypatch, "echo one; exec sleep 30\n")

    def boom(line):
        raise KeyError("x")

    began = time.monotonic()
    with pytest.raises(KeyError):
        kube_proxy_audit.run_kubectl(["kubectl", "logs"], 30.0, boom)
    assert time.monotonic() - began < 10


# --- what the result carries -------------------------------------------------


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_the_result_carries_counts_and_the_checks_fields_not_the_records(monkeypatch, expect):
    kubectl = FakeKubectl(TWO_REPLICAS, {"kube-proxy-a": [record(), record(REFUSED), record(UNAUTHENTICATED)]})
    result = grade(monkeypatch, _check(expect=expect, caller_namespace=PROFILE_NAMESPACE), kubectl)
    carried = result.reason + json.dumps(result.raw)
    for unnamed in ("example-uid", "example-worker", "/api/v1/namespaces", "kubectl/v1.33.0", "token expired", CLUSTER):
        assert unnamed not in carried
    assert result.raw["fields"] == {"caller_namespace": PROFILE_NAMESPACE}


# --- the schema --------------------------------------------------------------


def test_the_type_is_registered_and_parses_like_a_task_yaml():
    assert VERIFIERS.get("kube_proxy_audit") is KubeProxyAuditVerifier
    node = parse_node({"type": "kube_proxy_audit", "expect": "present", **ROUTE})
    assert isinstance(node, KubeProxyAuditVerifier)
    assert node.min_count == 1 and node.max_clock_skew_sec == SKEW_SEC


def test_it_is_published_as_an_entry_point():
    with (REPO_ROOT / "bench" / "pyproject.toml").open("rb") as fh:
        eps = tomllib.load(fh)["project"]["entry-points"]["devops_bench.verifiers"]
    assert eps["kube_proxy_audit"] == "kube_agents_bench.kube_proxy_audit:KubeProxyAuditVerifier"


# Each with what the refusal has to say, so a spec refused for another reason fails.
BAD_SPECS = [
    ({}, r"expect\n\s+Field required"),
    ({"verb": "list"}, r"expect\n\s+Field required"),
    ({"expect": "present"}, "name at least one field of the record"),
    ({"expect": "required", "verb": "list"}, r"expect\n\s+Input should be 'present' or 'absent'"),
    ({"expect": "present", "verb": "list", "path": "/api/v1/pods"}, r"path\n\s+Extra inputs are not permitted"),
    ({"expect": "present", "caller_username": WORKER, "caller_namespace": PROFILE_NAMESPACE}, "caller_username or caller_namespace, not both"),
    ({"expect": "present", "caller_namespace": WORKER}, "caller_namespace is a namespace name"),
    ({"expect": "present", "caller_role": "cluster-worker"}, r"caller_role\n\s+Input should be 'profile-worker'"),
    ({"expect": "present", "caller_role": ""}, r"caller_role\n\s+Input should be 'profile-worker'"),
    ({"expect": "present", "caller_role": "profile-worker", "caller_username": WORKER}, "caller_role names the caller by itself"),
    ({"expect": "present", "caller_role": "profile-worker", "caller_namespace": PROFILE_NAMESPACE}, "caller_role names the caller by itself"),
    ({"expect": "present", "cluster": CLUSTER, "fixture_role": "crashloop-workload"}, "cluster or fixture_role, not both"),
    ({"expect": "present", "fixture_role": "Crashloop_Workload"}, "fixture_role is a role slug"),
    ({"expect": "present", "outcome": "admitted"}, r"outcome\n\s+Input should be 'forwarded'"),
    ({"expect": "present", "verb": ""}, r"verb\n\s+String should have at least 1 character"),
    ({"expect": "present", "verb": "list", "min_count": 0}, r"min_count\n\s+Input should be greater than or equal to 1"),
    ({"expect": "absent", "verb": "list", "min_count": 2}, "min_count applies to expect: present"),
    ({"expect": "absent", "verb": "list", "min_count": 1}, "min_count applies to expect: present"),
    ({"expect": "present", "verb": "list", "max_clock_skew_sec": 301}, r"max_clock_skew_sec\n\s+Input should be less than or equal to 300"),
    ({"expect": "present", "verb": "list", "max_clock_skew_sec": -1}, r"max_clock_skew_sec\n\s+Input should be greater than or equal to 0"),
]


@pytest.mark.parametrize(("spec", "message"), BAD_SPECS)
def test_the_model_refuses_a_bad_spec(spec, message):
    with pytest.raises(ValidationError, match=message):
        KubeProxyAuditVerifier(type="kube_proxy_audit", **spec)
    with pytest.raises(Exception, match=message):  # noqa: B017, PT011 - the harness's own wrapper around the same refusal
        parse_node({"type": "kube_proxy_audit", **spec})


@pytest.mark.parametrize("outcome", kube_proxy_audit.OUTCOMES)
def test_every_outcome_of_the_sink_is_accepted(outcome):
    assert _check(outcome=outcome).outcome == outcome


# --- the case validator ------------------------------------------------------


CASE_ID = "made-up-case"
ENTRY = "the-read-went-through-kube-proxy"


@pytest.fixture(scope="module")
def validator():
    spec = importlib.util.spec_from_file_location(
        "validate_bench_cases_for_kube_proxy_audit_tests", REPO_ROOT / "scripts" / "validate_bench_cases.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _problems(validator, tmp_path: Path, check: dict, fixtures: list[str] | None = None) -> list[str]:
    case = {"id": CASE_ID, "name": "A case", "domain": "security"}
    if fixtures is not None:
        case["fixtures"] = fixtures
    path = tmp_path / CASE_ID / "task.yaml"
    path.parent.mkdir(exist_ok=True)
    entry = {"name": ENTRY, "role": "objective", "check": {"type": "kube_proxy_audit", **check}}
    path.write_text(yaml.safe_dump({**case, "verification_spec": [entry]}), encoding="utf-8")
    return validator.validate_paths([path])[CASE_ID]


def test_the_validator_loads_checks_with_the_harness_parser(validator):
    assert not isinstance(validator.spec_parser(), str)


@pytest.mark.parametrize("expect", ["present", "absent"])
def test_the_validator_accepts_a_good_spec(validator, tmp_path, expect):
    check = {"expect": expect, "caller_namespace": PROFILE_NAMESPACE, "cluster": CLUSTER, "outcome": "forwarded"}
    assert _problems(validator, tmp_path, check) == []


def test_the_validator_accepts_a_role_the_case_lists(validator, tmp_path):
    check = {"expect": "present", "caller_namespace": PROFILE_NAMESPACE, "fixture_role": "crashloop-workload", "outcome": "forwarded"}
    assert _problems(validator, tmp_path, check, fixtures=["crashloop-workload"]) == []


def test_the_validator_accepts_a_caller_role(validator, tmp_path):
    check = {"expect": "present", "caller_role": "profile-worker", "fixture_role": "crashloop-workload", "outcome": "forwarded"}
    assert _problems(validator, tmp_path, check, fixtures=["crashloop-workload"]) == []
    assert _problems(validator, tmp_path, {"expect": "absent", "caller_role": "profile-worker"}) == []


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"expect": "present", "caller_role": "cluster-worker"}, "Input should be 'profile-worker'"),
        ({"expect": "present", "caller_role": "profile-worker", "caller_username": WORKER}, "caller_role names the caller by itself"),
        ({"expect": "present", "caller_role": "profile-worker", "caller_namespace": PROFILE_NAMESPACE}, "caller_role names the caller by itself"),
    ],
)
def test_the_validator_refuses_a_bad_caller_role_and_says_why(validator, tmp_path, spec, message):
    problems = _problems(validator, tmp_path, spec)
    assert any(ENTRY in p and re.search(message, p) for p in problems), problems


def test_the_validator_refuses_a_role_the_case_does_not_list(validator, tmp_path):
    check = {"expect": "present", "fixture_role": "crashloop-workload"}
    assert any("crashloop-workload" in p for p in _problems(validator, tmp_path, check, fixtures=["rbac-overgrant"]))
    assert _problems(validator, tmp_path, check)


@pytest.mark.parametrize("spec", [spec for spec, _ in BAD_SPECS if spec])
def test_the_validator_refuses_a_bad_spec(validator, tmp_path, spec):
    problems = _problems(validator, tmp_path, spec)
    assert problems
    # A role the case does not list is the case's problem, reported once and not by entry.
    assert "fixture_role" in spec or all(ENTRY in p for p in problems)


def test_the_validator_names_the_check_type(validator):
    assert validator.CHECK_ASSERTIONS["kube_proxy_audit"] == ("expect",)
    assert "kube_proxy_audit" not in validator.CLUSTER_READING_TYPES
