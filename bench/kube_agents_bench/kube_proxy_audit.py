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

"""The ``kube_proxy_audit`` check: which requests reached ``kube-proxy`` during the run.

``kube-proxy`` writes one JSON record per request it finishes to its container
log (``k8s-api-proxy/pkg/k8sapiproxy/audit.go``, ``NewSlogAuditSink``, through
the ``slog`` JSON handler its ``main`` builds). A report or a cluster's state
says what an agent read; only these records say which route the read took. The
check counts the records written since the run started that carry every field
it names, and passes when at least ``min_count`` do (``expect: present``) or
when none does (``expect: absent``).

It reads every replica: a record is on whichever one served the request. A
read that is not whole can confirm a record and cannot rule one out, so a
replica whose log could not be read, one replaced during the run, one that
restarted more than its kept log covers, one whose log the kubelet rotated
during the run, fewer replicas read than the Deployment asks for, and an audit
line that does not parse are each ``status="error"`` unless the records that
were read already decide the check (enough matches for ``present``, any match
for ``absent``).

A record names its caller's ServiceAccount and the cluster, and no task, pod or
request: nothing in it says which run made the request. A check is therefore
only as narrow as its fields, and one keyed on the caller and the cluster
alone counts every case's workers that run at the same time
(``docs/designs/bench-case-format.md``, "The route a read took").

Its own module rather than a section of ``verifiers.py``, registered through the
same ``devops_bench.verifiers`` entry-point group.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from devops_bench.verification.base import VERIFIERS, VerificationStatus
from pydantic import Field, model_validator

from kube_agents_bench import fleet, onboarding, transcript
from kube_agents_bench.verifiers import _OnboardingPollVerifier

# The record. Every name below is k8s-api-proxy/pkg/k8sapiproxy/audit.go's: the
# message is `auditMessage`, the keys are its `auditKey*` constants, and the
# outcomes are its `Outcome` values. The golden records that package's test
# writes (GOLDEN_RECORDS, read by bench/tests/test_kube_proxy_audit.py) hold
# these in step with the sink.
AUDIT_MESSAGE = "k8s-api-proxy request"
KEY_OUTCOME = "outcome"
KEY_CLUSTER = "cluster"
KEY_VERB = "verb"
KEY_RESOURCE = "resource"
KEY_NAMESPACE = "namespace"
KEY_REASON = "rejection_reason"
KEY_USERNAME = "caller_username"
KEY_AUTHENTICATOR = "caller_authenticator"
OUTCOMES = (
    "forwarded",
    "unauthenticated",
    "auth_unavailable",
    "refused",
    "upstream_error",
    "aborted",
    "canceled",
    "throttled",
)
# Go's log/slog JSON handler: the message and time keys, the time as RFC 3339
# with up to nine fractional digits.
KEY_MESSAGE = "msg"
KEY_TIME = "time"
GOLDEN_RECORDS = "k8s-api-proxy/pkg/k8sapiproxy/testdata/audit_records.jsonl"

# A ServiceAccount's username, which `caller_namespace` matches by its
# namespace: `system:serviceaccount:<namespace>:<name>`.
_SERVICE_ACCOUNT_PREFIX = "system:serviceaccount:"
_USERNAME_SEPARATOR = ":"
# The one value of `caller_role`: any ServiceAccount of the namespace this
# install's AgentProfile workers run in, which is the agent's namespace with
# the operator's `profileNamespaceSuffix` (k8s-operator/internal/controller/
# agentprofile_namespace.go, `profileNamespaceName`).
CALLER_ROLE_PROFILE_WORKER = "profile-worker"
PROFILE_NAMESPACE_SUFFIX = "-profiles"
# What the result calls the namespace a `caller_role` resolved to.
_RAW_RESOLVED_CALLER_NAMESPACE = "resolved_caller_namespace"
# The cluster ID kube-proxy routes by, as kube-proxy/taskgate renders a task's
# target (`clusterIDFormat`).
_CLUSTER_ID_FORMAT = "gke_{project}_{location}_{cluster}"

# The operator's kube-proxy Deployment (k8s-operator/internal/controller/
# kube_proxy_manifests.go): `kubeProxySelector`'s component label and the
# container's name.
POD_SELECTOR = "kubeagents.x-k8s.io/component=kube-proxy"
CONTAINER = "kube-proxy"

# The kubectl command line: the binary, how it is pointed at the install, and
# the two subcommands with their flags.
_KUBECTL = "kubectl"
_KUBECONFIG_FLAG = "--kubeconfig"
_CONTEXT_FLAG = "--context"
_NAMESPACE_FLAG = "-n"
_GET = "get"
_OUTPUT_JSON = ("-o", "json")
_PODS = "pods"
_DEPLOYMENTS = "deployments"
_SELECTOR_FLAG = "-l"
_LOGS = "logs"
_CONTAINER_FLAG = "-c"
_SINCE_TIME_FLAG = "--since-time={}"
_TIMESTAMPS_FLAG = "--timestamps"
_LIMIT_BYTES_FLAG = "--limit-bytes={}"
# The environment that names the agent's cluster and namespace, as the other
# install-reading checks read it (kube_agents_bench/onboarding.py).
CONTEXT_ENV = "AGENT_CLUSTER_CONTEXT"
NAMESPACE_ENV = "AGENT_NAMESPACE"

# A container's states in a pod's status, and the flag that reads the container
# before the current one.
_STATE_RUNNING = "running"
_STATE_TERMINATED = "terminated"
_STATE_WAITING = "waiting"
_PREVIOUS_FLAG = "--previous"
# A terminated state's fields. A state the kubelet could not find the container
# for (reason ContainerStatusUnknown) carries neither an ID nor a finish time.
_CONTAINER_ID = "containerID"
_FINISHED_AT = "finishedAt"
# The pod condition that puts a pod among its Service's endpoints, and the
# status of one that does not hold.
_CONDITION_READY = "Ready"
_CONDITION_FALSE = "False"

# The line the proxy writes once per process, when it starts to serve:
# k8s-api-proxy/pkg/proxyserver/server.go's two `log.Printf("starting ...")`
# formats (TLS and plain HTTP) behind the date and time Go's `log` package
# puts first by default. kube-proxy's main goes through the same `serve`.
# bench/tests/test_kube_proxy_audit.py builds both lines from that source.
STARTUP_LINE_RE = re.compile(rb"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} starting \S.* \((?:TLS|plain HTTP)\) on \S")
# How much of a container's log is read from its first byte to find that line.
# The lines before it are the few warnings start-up writes, each well under a
# kibibyte.
HEAD_BYTES = 16 * 1024
# What separates the kubelet's timestamp from the line under --timestamps.
_TIMESTAMP_SEPARATOR = b" "
_LINE_END = b"\n"
# Pod phases: one whose containers have all exited, and one that has not
# started any.
_PHASES_ENDED = frozenset({"Failed", "Succeeded"})
_PHASE_PENDING = "Pending"

# The two values of `expect`.
EXPECT_PRESENT = "present"
EXPECT_ABSENT = "absent"

# What `kubectl logs --since-time` takes.
_SINCE_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# Python's datetime keeps microseconds; the handler writes up to nanoseconds.
_EXCESS_FRACTION_RE = re.compile(r"(\.\d{6})\d+")
_UTC_SUFFIX = "Z"
_UTC_OFFSET = "+00:00"

# How far before the run's start a record may be stamped and still count. The
# start is the runner's clock, taken before the agent is invoked, and the
# record's time is the proxy's node's, so the difference is what NTP leaves:
# well under a second. Five seconds covers that and stays shorter than the gap
# between two repetitions on one install, so the repetition before this one
# cannot satisfy the check. A case may widen it up to the bound.
_DEFAULT_CLOCK_SKEW_SEC = 5.0
_MAX_CLOCK_SKEW_SEC = 300.0
# Trailing characters of kubectl's stderr quoted in an error reason.
_REASON_TAIL_CHARS = 300
# The longest log line read as one line. An audit record is a few hundred
# bytes; a longer line is read in pieces, none of which is a record.
_MAX_LINE_BYTES = 1 << 20
# What a JSON object's line starts with.
_JSON_OBJECT_START = b"{"

_NO_TRANSCRIPT_REASON = (
    "the harness recorded no transcript for this run, so this check has no run to place "
    "kube-proxy's records in and refuses to grade it"
)
_NO_RUN_CLOCK_REASON = (
    "the run's transcript carries no start time (TranscriptSnapshot.started_at is unset), so "
    "this check cannot tell this run's requests from an earlier run's and refuses to grade it"
)

# Runs one kubectl command: (argv, timeout, on_line) -> (exit code, stdout,
# stderr). With `on_line`, stdout is handed over a line at a time and not kept.
LineSink = Callable[[bytes], None]
Kubectl = Callable[[list[str], float, LineSink | None], tuple[int, bytes, str]]


@dataclass
class Reading:
    """What one pass over the replicas' logs found. Counts and names only: no record is kept."""

    replicas: list[str] = field(default_factory=list)
    desired: int | None = None
    examined: int = 0
    matched: int = 0
    before_window: int = 0
    malformed: int = 0
    other_lines: int = 0
    # Per replica, the lines and bytes its logs gave for the window: how close
    # the read came to the size the kubelet rotates a container's log at.
    log_lines: dict[str, int] = field(default_factory=dict)
    log_bytes: dict[str, int] = field(default_factory=dict)
    restarted: list[str] = field(default_factory=list)
    # Of those, the ones whose earlier container's log was read with --previous.
    previous_read: list[str] = field(default_factory=list)
    not_started: list[str] = field(default_factory=list)
    # Pods left behind whose containers all ended before the window opened:
    # they served nothing in it and are no part of the reading.
    ended_before: list[str] = field(default_factory=list)
    # Why the read is not whole, one phrase per gap.
    gaps: list[str] = field(default_factory=list)

    def raw(self) -> dict[str, Any]:
        return {
            "replicas": self.replicas,
            "desired": self.desired,
            "examined": self.examined,
            "matched": self.matched,
            "before_window": self.before_window,
            "malformed": self.malformed,
            "other_lines": self.other_lines,
            "log_lines": self.log_lines,
            "log_bytes": self.log_bytes,
            "restarted": self.restarted,
            "previous_read": self.previous_read,
            "not_started": self.not_started,
            "ended_before": self.ended_before,
            "gaps": self.gaps,
        }


def run_kubectl(cmd: list[str], timeout: float, on_line: LineSink | None = None) -> tuple[int, bytes, str]:
    """Run ``cmd``; a kubectl that cannot run or times out raises.

    With ``on_line``, stdout goes to it one line at a time, so a replica's log
    for the window is never held whole.
    """
    if on_line is None:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
        return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", errors="replace")
    # Its own session, so the timeout can kill the whole group: a wrapper's
    # child that holds stdout would otherwise keep the read open past it.
    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors, start_new_session=True) as proc,
    ):
        lock = threading.Lock()
        read_ended = killed = False

        def kill_group() -> None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()

        def on_timeout() -> None:
            nonlocal killed
            # Under the lock with the reader's own mark, so a read that
            # reached its end as the timer fired is not called a timeout.
            with lock:
                if read_ended:
                    return
                killed = True
                kill_group()

        timer = threading.Timer(timeout, on_timeout)
        timer.start()
        try:
            while line := proc.stdout.readline(_MAX_LINE_BYTES):
                on_line(line)
            with lock:
                read_ended = True
            code = proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                # The sink raised: nothing reads the pipe now, so end the writer.
                kill_group()
        if killed:
            raise subprocess.TimeoutExpired(cmd, timeout)
        errors.seek(0)
        return code, b"", errors.read().decode("utf-8", errors="replace")


def agent_namespace() -> str:
    """The namespace of the install under test, as the other install-reading checks name it.

    A variable exported empty is the default too: an empty namespace would
    resolve a role to a namespace no caller is in.
    """
    return os.environ.get(NAMESPACE_ENV) or onboarding.DEFAULT_AGENT_NAMESPACE


def kubectl_base(kubeconfig: str | None) -> list[str]:
    """``kubectl`` on the agent's cluster and namespace, as the other install-reading checks reach it."""
    cmd = [_KUBECTL]
    if kubeconfig:
        cmd += [_KUBECONFIG_FLAG, kubeconfig]
    context = os.environ.get(CONTEXT_ENV)
    if context:
        cmd += [_CONTEXT_FLAG, context]
    return cmd + [_NAMESPACE_FLAG, agent_namespace()]


def parse_time(value: Any) -> datetime | None:
    """An RFC 3339 instant as the JSON handler and the Kubernetes API write it, or None."""
    if not isinstance(value, str) or not value:
        return None
    text = _EXCESS_FRACTION_RE.sub(r"\1", value)
    if text.endswith(_UTC_SUFFIX):
        text = text[: -len(_UTC_SUFFIX)] + _UTC_OFFSET
    try:
        instant = datetime.fromisoformat(text)
    except ValueError:
        return None
    return instant if instant.tzinfo else None


def audit_record(line: bytes) -> tuple[dict[str, Any] | None, bool]:
    """``(record, malformed)`` for one log line.

    An audit line is a JSON object whose message is the audit message. One
    without a readable time or an outcome is malformed, and so is a line that
    opens an object, carries the message and does not parse: a record cut
    short is a record lost. Any other line is not an audit line, whatever
    words it quotes.
    """
    if AUDIT_MESSAGE.encode() not in line:
        return None, False
    try:
        parsed = json.loads(line)
    except (ValueError, RecursionError):
        # RecursionError: nesting deeper than the parser goes.
        return None, line.lstrip().startswith(_JSON_OBJECT_START)
    if not isinstance(parsed, dict) or parsed.get(KEY_MESSAGE) != AUDIT_MESSAGE:
        return None, False
    if parse_time(parsed.get(KEY_TIME)) is None or not isinstance(parsed.get(KEY_OUTCOME), str):
        return None, True
    return parsed, False


def _container_status(pod: dict[str, Any]) -> dict[str, Any] | None:
    for status in (pod.get("status") or {}).get("containerStatuses") or []:
        if isinstance(status, dict) and status.get("name") == CONTAINER:
            return status
    return None


def _tail(stderr: str) -> str:
    return stderr.strip()[-_REASON_TAIL_CHARS:] or "(no stderr)"


def _listed(kubectl: Kubectl, base: list[str], what: list[str], timeout: float) -> tuple[list[Any] | None, str]:
    """The ``items`` of ``kubectl get <what> -o json``, or None and why not."""
    shown = " ".join([_KUBECTL, _GET, *what])
    try:
        code, out, err = kubectl([*base, _GET, *what, *_OUTPUT_JSON], timeout, None)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{shown} could not run: {exc}"
    if code != 0:
        return None, f"{shown} exited {code}: {_tail(err)}"
    try:
        items = json.loads(out).get("items")
    except (ValueError, AttributeError):
        items = None
    if not isinstance(items, list):
        return None, f"{shown} did not print a list"
    return items, ""


def desired_replicas(kubectl: Kubectl, base: list[str], timeout: float) -> tuple[int | None, str]:
    """How many replicas the Deployment that selects kube-proxy's pods asks for, or None and why not."""
    label, _, value = POD_SELECTOR.partition("=")
    items, why = _listed(kubectl, base, [_DEPLOYMENTS], timeout)
    if items is None:
        return None, why
    counts = []
    for item in items:
        spec = (item if isinstance(item, dict) else {}).get("spec") or {}
        if ((spec.get("selector") or {}).get("matchLabels") or {}).get(label) == value:
            replicas = spec.get("replicas")
            counts.append(replicas if isinstance(replicas, int) else 1)
    if not counts:
        return None, f"no Deployment selects {POD_SELECTOR}"
    return sum(counts), ""


def read_replicas(
    kubectl: Kubectl,
    base: list[str],
    since: datetime,
    run_start: datetime,
    matches: Callable[[dict[str, Any]], bool],
    timeout: float,
) -> tuple[Reading | None, str]:
    """Every replica's audit records since ``since``, counted against ``matches``.

    ``since`` is where the window opens; a pod created at or after
    ``run_start`` was created during the run. ``(None, why)`` when no
    replica's log could be read at all. A log that could not be read beside one
    that could is a gap in the reading.
    """
    items, why = _listed(kubectl, base, [_PODS, _SELECTOR_FLAG, POD_SELECTOR], timeout)
    if items is None:
        return None, f"could not list the kube-proxy pods: {why}"
    if not items:
        return None, f"no pod carries {POD_SELECTOR}: kube-proxy has no replica to read"

    reading = Reading()
    since_flag = _SINCE_TIME_FLAG.format(since.strftime(_SINCE_TIME_FORMAT))
    # Pods pending since before the run: each holds a replica's place and
    # served nothing, so it is no missing log.
    pending_before = 0
    for pod in items:
        metadata = pod.get("metadata") or {}
        name = str(metadata.get("name") or "")
        phase = (pod.get("status") or {}).get("phase")
        if phase in _PHASES_ENDED and _all_ended_before(pod, since):
            reading.ended_before.append(name)
            continue
        # Before the container's state: a replacement that has not started yet
        # still says that a pod with a log went away. No allowance for clocks:
        # a pod created before the run began cannot stand for a loss during it.
        created = parse_time(metadata.get("creationTimestamp"))
        new = created is None or created >= run_start
        if new:
            reading.gaps.append(f"{name} was created during the run, and a pod it replaced has no log left")
        status = _container_status(pod)
        state = (status or {}).get("state") or {}
        restarts = int((status or {}).get("restartCount") or 0)
        last = ((status or {}).get("lastState") or {}).get(_STATE_TERMINATED) or {}
        if not name or status is None or not (last or _STATE_RUNNING in state or _STATE_TERMINATED in state):
            # A container that never started served no request and has no log.
            reading.not_started.append(name)
            pending_before += phase == _PHASE_PENDING and not new
            continue
        # Which containers to read. A waiting container has no log of its own,
        # and neither has a terminated one the kubelet holds no container ID
        # for. kubectl answers a plain read of either with the last terminated
        # container's log, the one --previous gives too: one read, or its
        # records count twice.
        waiting = _STATE_WAITING in state
        ended = state.get(_STATE_TERMINATED)
        lost = isinstance(ended, dict) and not ended.get(_CONTAINER_ID)
        if lost:
            finished = parse_time(ended.get(_FINISHED_AT))
            if finished is None or finished >= since:
                reading.gaps.append(
                    f"the current container of {name} ended with no container ID and no finish time before the run, so its own log cannot be read"
                )
        logs: list[list[str]] = [[]] if last or not lost else []
        if last:
            finished = parse_time(last.get(_FINISHED_AT))
            if finished is None or finished >= since:
                reading.restarted.append(name)
                if not (waiting or lost):
                    logs.append([_PREVIOUS_FLAG])
                # How many containers ran before the earliest one read: the
                # count is the current container's number, and a waiting pod's
                # only log is that of the one before the current.
                unread_before = restarts if waiting else restarts - 1
                started = parse_time(last.get("startedAt"))
                if unread_before > 0 and (started is None or started >= since):
                    reading.gaps.append(
                        f"{name} restarted more than once during the run, and the log of a container before the ones read is gone"
                    )
        tally = _Tally(reading, since, matches)
        read_any = False
        for extra in logs:
            which = f"{name}'s previous container" if extra else name
            try:
                code, _, err = kubectl([*base, _LOGS, name, _CONTAINER_FLAG, CONTAINER, since_flag, *extra], timeout, tally)
            except (OSError, subprocess.SubprocessError) as exc:
                reading.gaps.append(f"the log of {which} could not be read: {exc}")
                continue
            except Exception as exc:  # noqa: BLE001 - one line must not end the check; the type alone, never the line
                reading.gaps.append(f"reading the log of {which} stopped on a {type(exc).__name__}")
                continue
            if code != 0:
                reading.gaps.append(f"kubectl logs of {which} exited {code}: {_tail(err)}")
                continue
            read_any = True
            if extra:
                reading.previous_read.append(name)
            # After the window's read, so a rotation up to here is seen.
            rotated = _head_gap(kubectl, base, name, extra, which, since, timeout)
            if rotated:
                reading.gaps.append(rotated)
        if read_any:
            reading.replicas.append(name)
        if tally.size:
            reading.log_lines[name] = tally.lines
            reading.log_bytes[name] = tally.size
        elif read_any:
            reading.log_lines[name] = reading.log_bytes[name] = 0
    if reading.malformed:
        reading.gaps.append(f"{reading.malformed} audit line(s) did not parse and were skipped")
    if not reading.replicas and not reading.matched:
        # A match from a read that then failed still decides the check; with
        # none, nothing was observed.
        why = "; ".join(reading.gaps) or f"none of the {len(items)} kube-proxy pod(s) has a container that ran in the window"
        return None, f"no kube-proxy replica's log could be read: {why}"
    reading.desired, why = desired_replicas(kubectl, base, timeout)
    if reading.desired is None:
        reading.gaps.append(f"how many replicas kube-proxy should have is unknown: {why}")
    elif len(reading.replicas) + pending_before < reading.desired:
        reading.gaps.append(f"{len(reading.replicas)} of the {reading.desired} replicas the Deployment asks for could be read")
    return reading, ""


def _all_ended_before(pod: dict[str, Any], since: datetime) -> bool:
    """Whether every container of the pod is terminated and ended before ``since``.

    A container ended at its finish time. One terminated without a finish
    time (``ContainerStatusUnknown``: the kubelet no longer found it) ended
    for this purpose when the pod stopped being Ready, the moment the Service
    stopped sending it new connections; with neither time the pod stays part
    of the reading. A request on a connection opened before that moment and
    served after it is not ruled out, a limit the contract states.
    """
    status = pod.get("status") or {}
    statuses = status.get("containerStatuses") or []
    unready = _unready_since(status)
    for container in statuses:
        ended = ((container or {}).get("state") or {}).get(_STATE_TERMINATED)
        if not isinstance(ended, dict):
            return False
        finish = parse_time(ended.get(_FINISHED_AT)) if ended.get(_FINISHED_AT) else unready
        if finish is None or finish >= since:
            return False
    return bool(statuses)


def _unready_since(status: dict[str, Any]) -> datetime | None:
    """When the pod's Ready condition last turned false, or None when it holds or is not there."""
    for condition in status.get("conditions") or []:
        if isinstance(condition, dict) and condition.get("type") == _CONDITION_READY:
            if condition.get("status") != _CONDITION_FALSE:
                return None
            return parse_time(condition.get("lastTransitionTime"))
    return None


def _head_gap(
    kubectl: Kubectl, base: list[str], name: str, extra: list[str], which: str, since: datetime, timeout: float
) -> str | None:
    """Why ``which``'s log may have lost records of the window to rotation, or None when it is whole.

    ``kubectl logs`` serves the container's current log file, and the kubelet
    starts a new one when it rotates. The proxy writes its start-up line once,
    so a file that still holds it near its head was never rotated; and a file
    whose first line the kubelet stamped before the window opened has held
    everything since. Any other head (a later first line, or no line at all)
    is a file that began inside the window: what came before it is gone.
    """
    head = [*base, _LOGS, name, _CONTAINER_FLAG, CONTAINER, _TIMESTAMPS_FLAG, _LIMIT_BYTES_FLAG.format(HEAD_BYTES), *extra]
    unknown = f"the head of the log of {which} could not be read, so whether the kubelet rotated it during the run is unknown"
    try:
        code, out, err = kubectl(head, timeout, None)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{unknown}: {exc}"
    if code != 0:
        return f"{unknown}: kubectl exited {code}: {_tail(err)}"
    first: datetime | None = None
    lines = [line for line in out.split(_LINE_END) if line.strip()]
    for index, line in enumerate(lines):
        stamp, _, written = line.partition(_TIMESTAMP_SEPARATOR)
        if STARTUP_LINE_RE.match(written):
            return None
        if index == 0:
            first = parse_time(stamp.decode("ascii", errors="replace"))
    if first is not None and first < since:
        return None
    if not lines:
        return f"the log of {which} holds no line, so it cannot be told from one the kubelet rotated during the run"
    return (
        f"the log of {which} does not begin with kube-proxy's start-up line and its first line is not from before "
        "the run, so the kubelet rotated it during the run and the records before that are gone"
    )


class _Tally:
    """Counts one replica's log lines into a reading as they arrive."""

    def __init__(self, reading: Reading, since: datetime, matches: Callable[[dict[str, Any]], bool]):
        self.reading = reading
        self.since = since
        self.matches = matches
        self.lines = 0
        self.size = 0

    def __call__(self, line: bytes) -> None:
        self.size += len(line)
        if not line.strip():
            return
        self.lines += 1
        record, malformed = audit_record(line)
        if malformed:
            self.reading.malformed += 1
        elif record is None:
            self.reading.other_lines += 1
        elif parse_time(record[KEY_TIME]) < self.since:
            self.reading.before_window += 1
        else:
            self.reading.examined += 1
            self.reading.matched += self.matches(record)


@VERIFIERS.register("kube_proxy_audit")
class KubeProxyAuditVerifier(_OnboardingPollVerifier):
    """Counts the audit records ``kube-proxy`` wrote since the run started that carry every named field.

    ``expect: present`` passes on ``min_count`` or more; ``expect: absent``
    passes on none. The caller is ``caller_username``, exactly, any
    ServiceAccount of ``caller_namespace``, or ``caller_role: profile-worker``,
    which is ``caller_namespace`` set to this install's profile namespace
    (``AGENT_NAMESPACE`` plus ``-profiles``); the cluster is ``cluster``, the ID
    the proxy routes by, or the seeded cluster carrying ``fixture_role``.
    ``outcome``, ``rejection_reason``, ``verb``, ``resource``, ``namespace``
    and ``caller_authenticator`` are compared exactly, and a record without a
    named field does not match. At least one field is required.

    The window opens at the run's start (``TranscriptSnapshot.started_at``)
    less ``max_clock_skew_sec``, on each record's own time, which is when its
    request ended.

    No field ties a record to this run: a record carries no task, pod or
    request ID. Every case's AgentProfile workers share one namespace, so a
    check that names only the caller and the cluster also counts the workers
    of a case running at the same time; name what only this case reads.

    A log the kubelet rotated during the run is a gap. ``kubectl logs`` serves
    the container's current file, so after each window read the check reads
    the file's head: it is whole when the proxy's start-up line is there or
    its first line is older than the window, and a gap otherwise. The file
    fills with every caller's requests since it began, so any run that
    straddles a rotation gets the gap, however few requests it made itself;
    so does one that follows a rotation after which the proxy wrote nothing
    until the window opened.

    Not detected: a replica removed during the run without a replacement.
    ``raw`` carries the bytes each replica's read gave.

    No transcript or start time, no kube-proxy pod, a pod list or every log
    that cannot be read, and a ``fixture_role`` the runner recorded no cluster
    for are ``status="error"``. So is a reading with a gap that the records
    read do not already decide.
    """

    type: Literal["kube_proxy_audit"]
    expect: Literal[EXPECT_PRESENT, EXPECT_ABSENT]  # type: ignore[valid-type]
    caller_username: str | None = Field(default=None, min_length=1)
    caller_namespace: str | None = Field(default=None, min_length=1)
    caller_role: Literal[CALLER_ROLE_PROFILE_WORKER] | None = None  # type: ignore[valid-type]
    cluster: str | None = Field(default=None, min_length=1)
    fixture_role: str | None = None
    outcome: Literal[OUTCOMES] | None = None  # type: ignore[valid-type]
    rejection_reason: str | None = Field(default=None, min_length=1)
    verb: str | None = Field(default=None, min_length=1)
    resource: str | None = Field(default=None, min_length=1)
    namespace: str | None = Field(default=None, min_length=1)
    caller_authenticator: str | None = Field(default=None, min_length=1)
    min_count: int = Field(default=1, ge=1)
    max_clock_skew_sec: float = Field(default=_DEFAULT_CLOCK_SKEW_SEC, ge=0, le=_MAX_CLOCK_SKEW_SEC)

    @model_validator(mode="after")
    def _one_way_to_name_each(self) -> KubeProxyAuditVerifier:
        if self.caller_username and self.caller_namespace:
            raise ValueError("set caller_username or caller_namespace, not both")
        if self.caller_role and (self.caller_username or self.caller_namespace):
            raise ValueError("caller_role names the caller by itself: set it without caller_username or caller_namespace")
        if self.caller_namespace and _USERNAME_SEPARATOR in self.caller_namespace:
            raise ValueError("caller_namespace is a namespace name, not a username")
        if self.fixture_role is not None and not fleet.ROLE_PATTERN.fullmatch(self.fixture_role):
            raise ValueError("fixture_role is a role slug from the fleet catalogue")
        if self.cluster and self.fixture_role:
            raise ValueError("set cluster or fixture_role, not both")
        if not self._named_fields():
            raise ValueError("name at least one field of the record; a check that matches every request asserts nothing about a route")
        if self.expect == EXPECT_ABSENT and "min_count" in self.model_fields_set:
            raise ValueError("min_count applies to expect: present; expect: absent fails on one record")
        return self

    def _named_fields(self) -> dict[str, str]:
        """The fields this check names, as written in the case."""
        names = (
            "caller_username", "caller_namespace", "caller_role", "cluster", "fixture_role", "outcome",
            "rejection_reason", "verb", "resource", "namespace", "caller_authenticator",
        )
        return {name: getattr(self, name) for name in names if getattr(self, name) is not None}

    def _caller_namespace(self) -> str | None:
        """The namespace whose ServiceAccounts match, or None when the check names none.

        ``caller_role`` is read against the environment at run time: the
        profile namespace differs per install and per lane.
        """
        if self.caller_role == CALLER_ROLE_PROFILE_WORKER:
            return agent_namespace() + PROFILE_NAMESPACE_SUFFIX
        return self.caller_namespace

    def _cluster_id(self) -> str | None:
        """The cluster ID to match, or None for any. FleetRoleUnresolved when the role has no recorded cluster."""
        if self.fixture_role is None:
            return self.cluster
        slot = fleet.slot_of_role(self.fixture_role)
        project = fleet.provisioned_project()
        cluster, location = fleet.recorded_clusters().get(slot, ("", ""))
        if not (project and cluster and location):
            raise fleet.FleetRoleUnresolved(
                f"the runner recorded no project, cluster name or location for slot {slot!r}, which carries "
                f"fixture role {self.fixture_role!r}, so its cluster ID cannot be built"
            )
        return _CLUSTER_ID_FORMAT.format(project=project, location=location, cluster=cluster)

    def _matcher(self, cluster_id: str | None) -> Callable[[dict[str, Any]], bool]:
        exact = {
            KEY_USERNAME: self.caller_username,
            KEY_CLUSTER: cluster_id,
            KEY_OUTCOME: self.outcome,
            KEY_REASON: self.rejection_reason,
            KEY_VERB: self.verb,
            KEY_RESOURCE: self.resource,
            KEY_NAMESPACE: self.namespace,
            KEY_AUTHENTICATOR: self.caller_authenticator,
        }
        wanted = {key: value for key, value in exact.items() if value is not None}
        caller_namespace = self._caller_namespace()
        prefix = f"{_SERVICE_ACCOUNT_PREFIX}{caller_namespace}{_USERNAME_SEPARATOR}" if caller_namespace else None

        def matches(record: dict[str, Any]) -> bool:
            if any(record.get(key) != value for key, value in wanted.items()):
                return False
            if prefix is None:
                return True
            username = record.get(KEY_USERNAME)
            if not isinstance(username, str) or not username.startswith(prefix):
                return False
            account = username[len(prefix) :]
            return bool(account) and _USERNAME_SEPARATOR not in account

        return matches

    def _kubectl(self) -> Kubectl:
        return run_kubectl

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        snap = transcript.get()
        if snap is None:
            return "error", _NO_TRANSCRIPT_REASON, None
        if not snap.started_at:
            return "error", _NO_RUN_CLOCK_REASON, None
        started = datetime.fromtimestamp(snap.started_at, tz=timezone.utc)
        since = started - timedelta(seconds=self.max_clock_skew_sec)
        try:
            cluster_id = self._cluster_id()
        except fleet.FleetRoleUnresolved as exc:
            return "error", str(exc), None
        reading, why = read_replicas(
            self._kubectl(), kubectl_base(self.kubeconfig), since, started, self._matcher(cluster_id), read_timeout
        )
        if reading is None:
            return "error", why, None
        return self._verdict(reading)

    def _verdict(self, reading: Reading) -> tuple[VerificationStatus, str, dict[str, Any]]:
        """Grade one reading. A gap leaves a decided check decided and an undecided one an error."""
        raw = {**reading.raw(), "fields": self._named_fields()}
        fields = ", ".join(f"{name}={value}" for name, value in self._named_fields().items())
        if self.caller_role:
            resolved = self._caller_namespace()
            raw[_RAW_RESOLVED_CALLER_NAMESPACE] = resolved
            fields += f" (caller_role resolved to caller_namespace={resolved})"
        read = f"{len(reading.replicas)} kube-proxy replica(s) read, {sum(reading.log_bytes.values())} byte(s) of log"
        if reading.restarted:
            read += f", {len(reading.restarted)} of them restarted during the run"
        if reading.previous_read:
            read += f", the previous container's log read too for {len(reading.previous_read)}"
        if reading.examined:
            counted = f"{reading.matched} of the {reading.examined} audit record(s) since the run started carry {fields}"
        else:
            counted = f"the logs read hold no audit record at all since the run started (no request reached those replicas); none carries {fields}"
        gaps = "; ".join(reading.gaps)
        beside = f"; not a whole reading: {gaps}" if gaps else ""

        if self.expect == EXPECT_PRESENT:
            if reading.matched >= self.min_count:
                return "pass", f"{counted} ({read}{beside})", raw
            need = f"{counted}, and the check needs {self.min_count}"
        else:
            if reading.matched:
                return "fail", f"{counted}, and the check allows none ({read}{beside})", raw
            need = counted
        if gaps:
            return "error", f"{need}, but the reading is not whole, so a matching record cannot be ruled out: {gaps} ({read})", raw
        if self.expect == EXPECT_PRESENT:
            return "fail", f"{need} ({read})", raw
        return "pass", f"{need} ({read})", raw
