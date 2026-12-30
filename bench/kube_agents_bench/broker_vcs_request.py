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

"""The ``broker_vcs_request`` check: whether the credential broker admitted a version-control verb for a profile caller during the run.

The broker counts each request of its version-control route in
``kubeagents_vcs_requests_total``, by verb, outcome and provider
(``agents/platform/scripts/credential_proxy.py``, ``VCS_REQUESTS_METRIC``).
The check reads that counter in each broker pod before the turn and after it.
It passes when the count for the case's verb, outcome and caller rose by
``min_count`` or more.

A case states the intent: the verb, the outcome and the caller. This module
holds how that is read. The counter has no label for the caller, so a verb has
a reading only when its other labels set the caller apart. One verb has such a
reading: ``capabilities``. For a profile caller the broker resolves the
repository of that verb, and the provider label names the forge. For each
other caller the provider label is ``none``. A case that names another verb,
outcome or caller fails at load.

The counter has no label for the task. A rise shows that the broker admitted
the verb for a profile caller between the two readings. It does not show that
the caller was the task of this run. A case that uses the check sets
``writes_alone: true``, so that no other unit of the lane runs between the
readings (``docs/designs/bench-case-format.md``, "A request the broker
admitted").

The harness takes the first reading before the prompt goes out, only for a
prompt that addresses a profile (``[bench:profile ...]``), and keeps it in the
transcript snapshot. The check takes the second reading. Each reading is keyed
by the pod's UID and the start of its broker container: a counter starts at
zero with its process.

The pods are those of the stateful broker. A pod of the exec tier answers 404
on the version-control route (``exec_pod_serves`` in the broker) and has
another component label, so it is not read.

Its own module rather than a section of ``verifiers.py``, registered through
the same ``devops_bench.verifiers`` entry-point group.
"""

from __future__ import annotations

import math
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from devops_bench.verification.base import VERIFIERS, VerificationStatus
from pydantic import Field, model_validator

from kube_agents_bench import profile_hook, transcript
from kube_agents_bench.kube_proxy_audit import Kubectl, _listed, _tail, kubectl_base, run_kubectl
from kube_agents_bench.verifiers import _NO_TRANSCRIPT_REASON, _OnboardingPollVerifier

# The counter. Each name is the broker's (agents/platform/scripts/
# credential_proxy.py): VCS_REQUESTS_METRIC, VCS_VERB_LABEL, TOOL_STATUS_LABEL,
# VCS_PROVIDER_LABEL, TOOL_STATUS_SUCCESS and VCS_PROVIDER_NONE.
# bench/tests/test_broker_vcs_request.py holds them equal to that source.
METRIC = "kubeagents_vcs_requests_total"
LABEL_VERB = "verb"
LABEL_STATUS = "status"
LABEL_PROVIDER = "provider"
STATUS_SUCCESS = "success"
PROVIDER_NONE = "none"
# The line the broker writes for the counter also when it has no series.
_TYPE_LINE = f"# TYPE {METRIC} counter"
_SERIES_RE = re.compile(r"^" + re.escape(METRIC) + r"\{([^}]*)\}\s+(\S+)\s*$")
_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')

# The words of a case: the one outcome and the one caller that have a reading.
OUTCOME_ADMITTED = "admitted"
CALLER_PROFILE = "profile"
VERB_CAPABILITIES = "capabilities"

# The pods of the stateful broker (k8s-operator/internal/controller/
# credential_proxy_manifests.go): the component label of `credentialProxySelector`
# and `credentialProxyContainerName`. The exec tier has the component
# `credential-proxy-exec-tier`, which this selector does not match.
POD_SELECTOR = "kubeagents.x-k8s.io/component=credential-proxy"
CONTAINER = "envoy-credential-proxy"
# The broker's metrics-only listener: the operator's `credentialProxyMetricsPort`
# (k8s-operator/internal/controller/platformagent_manifests.go).
METRICS_PORT = 8766
# The one program that runs in the container: the image's `python3`, as CI's
# scrape uses it (hack/ci-env.sh), with no shell. It reads the metrics
# listener on the pod's loopback and prints the counter's series and its TYPE
# line, and no other text of the pod. A literal, and the whole command after
# kubectl's `--`: no part of it comes from a case, a prompt or the
# environment. The test file holds the exact text.
SCRAPE = (
    "import sys, urllib.request; "
    'text = urllib.request.urlopen("http://127.0.0.1:8766/metrics", timeout=10).read().decode(); '
    'keep = ("kubeagents_vcs_requests_total{", "# TYPE kubeagents_vcs_requests_total "); '
    'sys.stdout.write("".join(line + "\\n" for line in text.splitlines() if line.startswith(keep)))'
)
SCRAPE_ARGV: tuple[str, ...] = ("python3", "-c", SCRAPE)

# The kubectl subcommands and flags of a reading.
_PODS = "pods"
_SELECTOR_FLAG = "-l"
_EXEC = "exec"
_CONTAINER_FLAG = "-c"
_END_OF_FLAGS = "--"
# A pod's phases after each of its containers ended: it serves no request.
_PHASES_ENDED = frozenset({"Failed", "Succeeded"})
_STATE_RUNNING = "running"
# What joins a pod's UID and the start of its container into the key of a reading.
_KEY_SEPARATOR = "@"

# The longest one kubectl call of the first reading may take. The harness
# takes that reading before each profile ask, so it is bounded as CI bounds
# its own scrape of the broker (CREDENTIAL_PROXY_SCRAPE_BOUND_SECONDS in
# hack/ci-env.sh).
FIRST_READ_TIMEOUT_SEC = 30.0

# The keys of a reading in the transcript snapshot and in a result's `raw`.
_RAW_COUNTS = "counts"
_RAW_PODS = "pods"
_RAW_ENDED = "ended"
_RAW_GAPS = "gaps"

_NO_FIRST_READING_REASON = (
    "the harness took no first reading of the broker's counter for this run: it takes one only for a prompt "
    f"that addresses a profile ({profile_hook.PROFILE_DIRECTIVE} ...]), so this check has no count to compare and "
    "refuses to grade it"
)


def _admitted_for_a_profile(labels: Mapping[str, str]) -> bool:
    """Whether a series counts requests that the broker admitted for a profile caller.

    True for ``capabilities`` alone: the broker resolves that verb's repository
    only for a profile caller, and only a resolve gives the provider a value
    other than ``none``.
    """
    return labels.get(LABEL_STATUS) == STATUS_SUCCESS and labels.get(LABEL_PROVIDER, PROVIDER_NONE) != PROVIDER_NONE


# Each (verb, outcome, caller) that has a reading, with the series it sums.
_READINGS: dict[tuple[str, str, str], Callable[[Mapping[str, str]], bool]] = {
    (VERB_CAPABILITIES, OUTCOME_ADMITTED, CALLER_PROFILE): _admitted_for_a_profile,
}


def reading_id(verb: str, outcome: str, caller: str) -> str:
    """The name of one reading in a pod's counts."""
    return f"{verb}/{outcome}/{caller}"


@dataclass
class Reading:
    """One pass over the broker pods. Counts and names only."""

    # Per pod key (UID and container start), the count of each reading.
    counts: dict[str, dict[str, float]] = field(default_factory=dict)
    # Per pod key, the pod's name.
    pods: dict[str, str] = field(default_factory=dict)
    # Pods whose containers all ended: they serve nothing and are no part of the reading.
    ended: list[str] = field(default_factory=list)
    # Why the pass is not whole, one phrase per gap.
    gaps: list[str] = field(default_factory=list)

    def raw(self) -> dict[str, Any]:
        return {_RAW_COUNTS: self.counts, _RAW_PODS: self.pods, _RAW_ENDED: self.ended, _RAW_GAPS: self.gaps}


def count_series(text: str, verb: str, wanted: Callable[[Mapping[str, str]], bool]) -> tuple[float | None, str]:
    """The sum of ``verb``'s series that ``wanted`` takes in one scrape, or None and why the text is no reading.

    A counter with labels has no series before its first count, so no series
    is a count of zero. The broker writes the counter's TYPE line also then; a
    text without that line is not the broker's metrics.
    """
    lines = text.splitlines()
    if _TYPE_LINE not in lines:
        return None, f"the answer holds no '{_TYPE_LINE}' line"
    total = 0.0
    for line in lines:
        if not line.startswith(METRIC + "{"):
            continue
        match = _SERIES_RE.match(line)
        if match is None:
            return None, f"a line of {METRIC} did not parse"
        try:
            value = float(match.group(2))
        except ValueError:
            return None, f"a value of {METRIC} is not a number"
        if not math.isfinite(value) or value < 0:
            return None, f"a value of {METRIC} is not a count"
        labels = dict(_LABEL_RE.findall(match.group(1)))
        if labels.get(LABEL_VERB) == verb and wanted(labels):
            total += value
    return total, ""


def _container_start(pod: Mapping[str, Any]) -> str | None:
    """When the pod's broker container started, or None when it is not running."""
    for status in (pod.get("status") or {}).get("containerStatuses") or []:
        if isinstance(status, dict) and status.get("name") == CONTAINER:
            running = (status.get("state") or {}).get(_STATE_RUNNING)
            started = running.get("startedAt") if isinstance(running, dict) else None
            return started if isinstance(started, str) and started else None
    return None


def take_reading(kubectl: Kubectl, base: list[str], timeout: float) -> Reading:
    """The counts of each broker pod now. A pod list that cannot be read is a reading with no pod and one gap."""
    reading = Reading()
    items, why = _listed(kubectl, base, [_PODS, _SELECTOR_FLAG, POD_SELECTOR], timeout)
    if items is None:
        reading.gaps.append(f"could not list the broker pods: {why}")
        return reading
    for pod in items:
        pod = pod if isinstance(pod, dict) else {}
        metadata = pod.get("metadata") or {}
        name, uid = str(metadata.get("name") or ""), str(metadata.get("uid") or "")
        if (pod.get("status") or {}).get("phase") in _PHASES_ENDED:
            reading.ended.append(name)
            continue
        started = _container_start(pod)
        if not name or not uid or started is None:
            reading.gaps.append(f"the {CONTAINER} container of {name or 'a pod with no name'} is not running, so its count is unknown")
            continue
        command = [*base, _EXEC, name, _CONTAINER_FLAG, CONTAINER, _END_OF_FLAGS, *SCRAPE_ARGV]
        try:
            code, out, err = kubectl(command, timeout, None)
        except (OSError, subprocess.SubprocessError) as exc:
            reading.gaps.append(f"the counter of {name} could not be read: {exc}")
            continue
        if code != 0:
            reading.gaps.append(f"the scrape of {name} exited {code}: {_tail(err)}")
            continue
        text = out.decode("utf-8", errors="replace")
        counts: dict[str, float] = {}
        for (verb, outcome, caller), wanted in _READINGS.items():
            count, why = count_series(text, verb, wanted)
            if count is None:
                reading.gaps.append(f"the scrape of {name} is no reading: {why}")
                break
            counts[reading_id(verb, outcome, caller)] = count
        else:
            key = uid + _KEY_SEPARATOR + started
            reading.counts[key] = counts
            reading.pods[key] = name
    if not items:
        reading.gaps.append(f"no pod carries {POD_SELECTOR}: the broker has no pod to read")
    elif not reading.pods and not reading.gaps:
        # Every listed pod had ended: nothing was read, which is no reading of
        # a count of zero.
        reading.gaps.append(f"no running pod carries {POD_SELECTOR}: every listed pod has ended")
    return reading


def first_reading(prompt: str) -> dict[str, Any] | None:
    """The reading the harness takes before it sends ``prompt``, or None when the prompt addresses no profile.

    A read that fails is a reading with a gap and no count. It raises nothing:
    a case with no ``broker_vcs_request`` check must not fail on it.
    """
    if not profile_hook.is_profile_ask(prompt):
        return None
    try:
        return take_reading(run_kubectl, kubectl_base(None), FIRST_READ_TIMEOUT_SEC).raw()
    except Exception as exc:  # noqa: BLE001 - the first reading must not end a run; the type alone
        return Reading(gaps=[f"the first reading stopped on a {type(exc).__name__}"]).raw()


@VERIFIERS.register("broker_vcs_request")
class BrokerVcsRequestVerifier(_OnboardingPollVerifier):
    """Passes when the broker's count of ``verb`` with ``outcome`` for ``caller`` rose by ``min_count`` or more during the run.

    ``verb``, ``outcome`` and ``caller`` are required. The module has a reading
    for ``verb: capabilities``, ``outcome: admitted``, ``caller: profile`` and
    for no other set; a case with another set fails at load.

    The rise is the sum over the broker pods that are in both readings with
    the same UID and the same container start. A rise that is seen is a pass,
    also when the reading has a gap. With no gap, a rise below ``min_count``
    is a fail. A gap leaves a rise below ``min_count`` not decided, which is
    ``status="error"``: no first reading, a pod list or a scrape that failed,
    a pod in one reading only, a container that started again, or a count
    that got smaller.

    No label ties a count to this run. The case runs alone
    (``writes_alone: true``); the check does not verify that.

    Both readings go to the agent's own install, as the harness addresses it.
    A case that sets ``kubeconfig`` fails at load: the second reading would
    then go to another cluster than the first.

    Each run of the check takes a new second reading, so its entry must be
    ``mode: assert``. The model does not see the entry's mode;
    ``scripts/validate_bench_cases.py`` refuses any other mode.
    """

    type: Literal["broker_vcs_request"]
    verb: str = Field(min_length=1)
    outcome: Literal[OUTCOME_ADMITTED]  # type: ignore[valid-type]
    caller: Literal[CALLER_PROFILE]  # type: ignore[valid-type]
    min_count: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _has_a_reading(self) -> BrokerVcsRequestVerifier:
        if (self.verb, self.outcome, self.caller) not in _READINGS:
            readable = ", ".join(sorted(verb for verb, _, _ in _READINGS))
            raise ValueError(
                f"no label of {METRIC} sets a {self.caller} caller apart for verb {self.verb!r}, so the check "
                f"has no reading for it; the verbs with a reading: {readable}"
            )
        if self.kubeconfig is not None:
            raise ValueError(
                "kubeconfig is not a field of this check: both readings go to the agent's own install, and the "
                "harness takes the first one with no kubeconfig of a case"
            )
        return self

    def _kubectl(self) -> Kubectl:
        return run_kubectl

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        snap = transcript.get()
        if snap is None:
            return "error", _NO_TRANSCRIPT_REASON, None
        if snap.broker_vcs_first is None:
            return "error", _NO_FIRST_READING_REASON, None
        # The same base as the first reading's: the agent's own install.
        second = take_reading(self._kubectl(), kubectl_base(None), read_timeout)
        return self._verdict(snap.broker_vcs_first, second)

    def _verdict(
        self, first: Mapping[str, Any], second: Reading
    ) -> tuple[VerificationStatus, str, dict[str, Any]]:
        """Grade the two readings. A gap leaves a rise that is seen a pass, and anything less an error."""
        name = reading_id(self.verb, self.outcome, self.caller)
        before: Mapping[str, Mapping[str, float]] = first.get(_RAW_COUNTS) or {}
        before_pods: Mapping[str, str] = first.get(_RAW_PODS) or {}
        gaps = [f"first reading: {gap}" for gap in first.get(_RAW_GAPS) or []]
        gaps += [f"second reading: {gap}" for gap in second.gaps]
        rise = 0.0
        compared: list[str] = []
        for key, counts in second.counts.items():
            pod = second.pods[key]
            if key not in before:
                gaps.append(f"{pod} is not in the first reading with this UID and container start: the pod is new, or its container started again")
                continue
            # A reading the first pass did not hold counts from zero, as a series with no count does.
            delta = counts[name] - before[key].get(name, 0.0)
            if delta < 0:
                gaps.append(f"the count of {pod} got smaller between the readings")
                continue
            compared.append(pod)
            rise += delta
        for key in before:
            if key not in second.counts:
                gaps.append(f"{before_pods.get(key, key)} is in the first reading only, with this UID and container start")
        raw = {
            "reading": name,
            "rise": rise,
            "min_count": self.min_count,
            "compared": compared,
            "first": dict(first),
            "second": second.raw(),
            _RAW_GAPS: gaps,
        }
        counted = (
            f"the broker's count of {self.verb} requests {self.outcome} for a {self.caller} caller rose by {rise:g} "
            f"over {len(compared)} broker pod(s) read before and after the turn"
        )
        beside = "; ".join(gaps)
        if rise >= self.min_count:
            return "pass", counted + (f" (not a whole reading: {beside})" if beside else ""), raw
        need = f"{counted}, and the check needs {self.min_count}"
        if gaps:
            return "error", f"{need}, but the reading is not whole, so a request cannot be ruled out: {beside}", raw
        return "fail", need, raw
