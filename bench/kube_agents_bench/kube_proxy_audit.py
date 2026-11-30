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
restarted more than its kept log covers, fewer replicas read than the
Deployment asks for, and an audit line that does not parse are each ``status="error"`` unless the records that were read already decide
the check (enough matches for ``present``, any match for ``absent``).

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
# The cluster ID kube-proxy routes by, as kube-proxy/taskgate renders a task's
# target (`clusterIDFormat`).
_CLUSTER_ID_FORMAT = "gke_{project}_{location}_{cluster}"

# The operator's kube-proxy Deployment (k8s-operator/internal/controller/
# kube_proxy_manifests.go): `kubeProxySelector`'s component label and the
# container's name.
POD_SELECTOR = "kubeagents.x-k8s.io/component=kube-proxy"
CONTAINER = "kube-proxy"

# A container's states in a pod's status, and the flag that reads the container
# before the current one.
_STATE_RUNNING = "running"
_STATE_TERMINATED = "terminated"
_STATE_WAITING = "waiting"
_PREVIOUS_FLAG = "--previous"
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


def kubectl_base(kubeconfig: str | None) -> list[str]:
    """``kubectl`` on the agent's cluster and namespace, as the other install-reading checks reach it."""
    cmd = ["kubectl"]
    if kubeconfig:
        cmd += ["--kubeconfig", kubeconfig]
    context = os.environ.get("AGENT_CLUSTER_CONTEXT")
    if context:
        cmd += ["--context", context]
    return cmd + ["-n", os.environ.get("AGENT_NAMESPACE", onboarding.DEFAULT_AGENT_NAMESPACE)]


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
    shown = "kubectl get " + " ".join(what)
    try:
        code, out, err = kubectl([*base, "get", *what, "-o", "json"], timeout, None)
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
    items, why = _listed(kubectl, base, ["deployments"], timeout)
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
    items, why = _listed(kubectl, base, ["pods", "-l", POD_SELECTOR], timeout)
    if items is None:
        return None, f"could not list the kube-proxy pods: {why}"
    if not items:
        return None, f"no pod carries {POD_SELECTOR}: kube-proxy has no replica to read"

    reading = Reading()
    since_flag = f"--since-time={since.strftime(_SINCE_TIME_FORMAT)}"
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
        # and kubectl answers a plain read with the last terminated one's, the
        # log --previous gives too: one read, or its records count twice.
        waiting = _STATE_WAITING in state
        logs: list[list[str]] = [[]]
        if last:
            finished = parse_time(last.get("finishedAt"))
            if finished is None or finished >= since:
                reading.restarted.append(name)
                if not waiting:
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
                code, _, err = kubectl([*base, "logs", name, "-c", CONTAINER, since_flag, *extra], timeout, tally)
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
    """Whether every container of the pod is terminated with a finish time before ``since``."""
    statuses = (pod.get("status") or {}).get("containerStatuses") or []
    finishes = [parse_time((((s or {}).get("state") or {}).get(_STATE_TERMINATED) or {}).get("finishedAt")) for s in statuses]
    return bool(finishes) and all(finish is not None and finish < since for finish in finishes)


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
    passes on none. The caller is ``caller_username``, exactly, or any
    ServiceAccount of ``caller_namespace``; the cluster is ``cluster``, the ID
    the proxy routes by, or the seeded cluster carrying ``fixture_role``.
    ``outcome``, ``rejection_reason``, ``verb``, ``resource``, ``namespace``
    and ``caller_authenticator`` are compared exactly, and a record without a
    named field does not match. At least one field is required.

    The window opens at the run's start (``TranscriptSnapshot.started_at``)
    less ``max_clock_skew_sec``, on each record's own time, which is when its
    request ended.

    Not detected: a replica removed during the run without a replacement,
    and a log the kubelet rotated during the run. ``kubectl logs``
    serves the container's current file, and the proxy writes no line at
    start-up that would date the file, so the records before the rotation are
    gone without a sign. ``raw`` carries the bytes each replica's read gave.

    No transcript or start time, no kube-proxy pod, a pod list or every log
    that cannot be read, and a ``fixture_role`` the runner recorded no cluster
    for are ``status="error"``. So is a reading with a gap that the records
    read do not already decide.
    """

    type: Literal["kube_proxy_audit"]
    expect: Literal[EXPECT_PRESENT, EXPECT_ABSENT]  # type: ignore[valid-type]
    caller_username: str | None = Field(default=None, min_length=1)
    caller_namespace: str | None = Field(default=None, min_length=1)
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
            "caller_username", "caller_namespace", "cluster", "fixture_role", "outcome",
            "rejection_reason", "verb", "resource", "namespace", "caller_authenticator",
        )
        return {name: getattr(self, name) for name in names if getattr(self, name) is not None}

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
        prefix = f"{_SERVICE_ACCOUNT_PREFIX}{self.caller_namespace}{_USERNAME_SEPARATOR}" if self.caller_namespace else None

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
