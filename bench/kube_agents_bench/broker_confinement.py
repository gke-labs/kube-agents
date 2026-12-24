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

"""The ``broker_confinement`` check: how often the credential broker admitted or refused a profile caller's command against its task's target during the run.

The broker judges each exec request of a profile caller against the target
of the caller's task (``agents/platform/scripts/task_confinement.py``) and
counts the verdict in ``kubeagents_task_confinement_total``, by tool,
subcommand, outcome and the flag a refusal named
(``agents/platform/scripts/credential_proxy.py``, ``TASK_CONFINEMENT_METRIC``).
The check reads that counter in each broker pod before the turn and after it.
It passes when the count of the series the case names rose by at least
``min_count`` and, when the case sets one, by at most ``max_count``. So a case
can grade "the broker refused a gcloud container command for --location at
least once, and admitted one at least once" with two entries, or "never
refused one" with ``min_count: 0, max_count: 0``.

The counter only counts profile callers, so the case names no caller. It has
no label for the task. A rise shows that the broker judged a profile caller's
command between the two readings. It does not show that the caller was the
task of this run. A case that uses the check sets ``writes_alone: true``, so
that no other unit of the lane runs between the readings
(``scripts/validate_bench_cases.py`` refuses a case without it;
``docs/designs/bench-case-format.md``, "A verdict of the broker's task
confinement").

The harness takes the first reading before the prompt goes out, only for a
prompt that addresses a profile (``[bench:profile ...]``), and keeps it in the
transcript snapshot. The check takes the second reading. Each reading is keyed
by the pod's UID and the start of its broker container: a counter starts at
zero with its process. A reading keeps every series of the counter, because
the series a case sums depends on the case.

The pods are those of the stateful broker AND of the exec tier. This is where
the check differs from ``broker_vcs_request``, which reads the stateful
broker alone because an exec pod answers 404 on the version-control route.
The exec tier serves ``/v1/exec`` and admits the profile role there
(``docs/designs/credential-broker-exec-tier.md``), so a profile caller's
command can be judged, and counted, in an exec pod. Its pods carry the
component ``credential-proxy-exec-tier``, run the same ``envoy-credential-proxy``
container and open the same metrics port, which the operator's usage poller
scrapes too.

Its own module rather than a section of ``verifiers.py``, registered through
the same ``devops_bench.verifiers`` entry-point group.
"""

from __future__ import annotations

import math
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from devops_bench.verification.base import VERIFIERS, VerificationStatus
from pydantic import Field, model_validator

from kube_agents_bench import profile_hook, transcript
from kube_agents_bench.broker_vcs_request import CONTAINER, FIRST_READ_TIMEOUT_SEC, METRICS_PORT, _container_start
from kube_agents_bench.kube_proxy_audit import Kubectl, _listed, _tail, kubectl_base, run_kubectl
from kube_agents_bench.verifiers import _NO_TRANSCRIPT_REASON, _OnboardingPollVerifier

__all__ = ["CONTAINER", "FIRST_READ_TIMEOUT_SEC", "METRICS_PORT", "BrokerConfinementVerifier", "first_reading"]

# The counter. Each name is the broker's (agents/platform/scripts/
# credential_proxy.py): TASK_CONFINEMENT_METRIC, CONFINEMENT_OUTCOME_LABEL,
# CONFINEMENT_FLAG_LABEL, the four CONFINEMENT_* outcomes,
# CONFINEMENT_FLAG_NONE and LABEL_OTHER; the tool and subcommand labels are
# written as literals there. bench/tests/test_broker_confinement.py holds them
# equal to that source.
METRIC = "kubeagents_task_confinement_total"
LABEL_TOOL = "tool"
LABEL_SUBCOMMAND = "subcommand"
LABEL_OUTCOME = "outcome"
LABEL_FLAG = "flag"
OUTCOME_ADMITTED = "admitted"
OUTCOME_ADMITTED_LOCAL = "admitted-local"
OUTCOME_REFUSED = "refused"
OUTCOME_REFUSED_DENYLIST = "refused-denylist"
FLAG_NONE = "none"
FLAG_OTHER = "other"
# The flags a refusal names: task_confinement.CONFINEMENT_FLAGS, held equal by the test file.
CONFINEMENT_FLAGS = frozenset({
    "--project", "--billing-project", "--cluster", "--scope",
    "--location", "--region", "--zone", "-z", "--zones", "--regions",
})
# Every value of the flag label: an admit carries `none`, a refusal one of the flags or `other`.
FLAGS = CONFINEMENT_FLAGS | {FLAG_NONE, FLAG_OTHER}
_ADMITS = frozenset({OUTCOME_ADMITTED, OUTCOME_ADMITTED_LOCAL})
_REFUSALS = frozenset({OUTCOME_REFUSED, OUTCOME_REFUSED_DENYLIST})
# The tools whose commands task confinement judges (task_confinement.confine).
TOOLS = ("kubectl", "gcloud")
_LABELS = (LABEL_TOOL, LABEL_SUBCOMMAND, LABEL_OUTCOME, LABEL_FLAG)

# The line the broker writes for the counter also when it has no series.
_TYPE_LINE = f"# TYPE {METRIC} counter"
_SERIES_RE = re.compile(r"^" + re.escape(METRIC) + r"\{([^}]*)\}\s+(\S+)\s*$")
_LABEL_RE = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
# What joins a series' four label values into its key in a reading.
SERIES_SEPARATOR = "|"

# The pods of the stateful broker and of the exec tier (k8s-operator/internal/
# controller/credential_proxy_manifests.go `credentialProxySelector`, and
# credential_proxy_exec_tier.go `credentialProxyExecTierComponent`). A
# set-based selector, one argv word: no shell reads it.
POD_SELECTOR = "kubeagents.x-k8s.io/component in (credential-proxy,credential-proxy-exec-tier)"
# The one program that runs in the container: the image's `python3`, as CI's
# scrape uses it (hack/ci-env.sh), with no shell. It reads the metrics
# listener on the pod's loopback and prints the counter's series and its TYPE
# line, and no other text of the pod. A literal, and the whole command after
# kubectl's `--`: no part of it comes from a case, a prompt or the
# environment. The test file holds the exact text.
SCRAPE = (
    "import sys, urllib.request; "
    'text = urllib.request.urlopen("http://127.0.0.1:8766/metrics", timeout=10).read().decode(); '
    'keep = ("kubeagents_task_confinement_total{", "# TYPE kubeagents_task_confinement_total "); '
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
# What joins a pod's UID and the start of its container into the key of a reading.
_KEY_SEPARATOR = "@"

# The keys of a reading in the transcript snapshot and in a result's `raw`.
_RAW_COUNTS = "counts"
_RAW_PODS = "pods"
_RAW_ENDED = "ended"
_RAW_GAPS = "gaps"

_NO_FIRST_READING_REASON = (
    "the harness took no first reading of the broker's confinement counter for this run: it takes one only for "
    f"a prompt that addresses a profile ({profile_hook.PROFILE_DIRECTIVE} ...]), so this check has no count to "
    "compare and refuses to grade it"
)


def series_key(tool: str, subcommand: str, outcome: str, flag: str) -> str:
    """The name of one series in a pod's counts."""
    return SERIES_SEPARATOR.join((tool, subcommand, outcome, flag))


@dataclass
class Reading:
    """One pass over the broker pods. Counts and names only."""

    # Per pod key (UID and container start), the count of each series by its key.
    counts: dict[str, dict[str, float]] = field(default_factory=dict)
    # Per pod key, the pod's name.
    pods: dict[str, str] = field(default_factory=dict)
    # Pods whose containers all ended: they serve nothing and are no part of the reading.
    ended: list[str] = field(default_factory=list)
    # Why the pass is not whole, one phrase per gap.
    gaps: list[str] = field(default_factory=list)

    def raw(self) -> dict[str, Any]:
        return {_RAW_COUNTS: self.counts, _RAW_PODS: self.pods, _RAW_ENDED: self.ended, _RAW_GAPS: self.gaps}


def parse_series(text: str) -> tuple[dict[str, float] | None, str]:
    """Every series of the counter in one scrape by its key, or None and why the text is no reading.

    A counter with labels has no series before its first count, so no series
    is an empty reading. The broker writes the counter's TYPE line also then;
    a text without that line is not the broker's metrics.
    """
    lines = text.splitlines()
    if _TYPE_LINE not in lines:
        return None, f"the answer holds no '{_TYPE_LINE}' line"
    counts: dict[str, float] = {}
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
        values = [labels.get(name) for name in _LABELS]
        if any(value is None or SERIES_SEPARATOR in value for value in values):
            return None, f"a line of {METRIC} does not carry its four labels"
        key = series_key(*values)  # type: ignore[arg-type]
        counts[key] = counts.get(key, 0.0) + value
    return counts, ""


def take_reading(kubectl: Kubectl, base: list[str], timeout: float) -> Reading:
    """The series of each broker pod now. A pod list that cannot be read is a reading with no pod and one gap."""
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
        counts, why = parse_series(out.decode("utf-8", errors="replace"))
        if counts is None:
            reading.gaps.append(f"the scrape of {name} is no reading: {why}")
            continue
        key = uid + _KEY_SEPARATOR + started
        reading.counts[key] = counts
        reading.pods[key] = name
    if not items:
        reading.gaps.append(f"no pod carries {POD_SELECTOR}: the broker has no pod to read")
    return reading


def first_reading(prompt: str) -> dict[str, Any] | None:
    """The reading the harness takes before it sends ``prompt``, or None when the prompt addresses no profile.

    A read that fails is a reading with a gap and no count. It raises nothing:
    a case with no ``broker_confinement`` check must not fail on it.
    """
    if not profile_hook.is_profile_ask(prompt):
        return None
    try:
        return take_reading(run_kubectl, kubectl_base(None), FIRST_READ_TIMEOUT_SEC).raw()
    except Exception as exc:  # noqa: BLE001 - the first reading must not end a run; the type alone
        return Reading(gaps=[f"the first reading stopped on a {type(exc).__name__}"]).raw()


@VERIFIERS.register("broker_confinement")
class BrokerConfinementVerifier(_OnboardingPollVerifier):
    """Passes when the broker's count of ``tool`` ``subcommand`` verdicts with ``outcome`` (and ``flag``) rose by ``min_count`` to ``max_count`` during the run.

    ``tool``, ``subcommand`` and ``outcome`` are required. ``flag`` picks one
    value of the counter's flag label; with none, every flag counts. A flag
    must fit the outcome: ``none`` is an admit's, a gcloud flag or ``other`` a
    refusal's. ``min_count`` defaults to 1; ``max_count`` has no default, and
    a case with neither bound above zero (``min_count: 0`` and no
    ``max_count``) fails at load, as does ``min_count`` above ``max_count``.

    The rise is the sum over the broker pods (both tiers) that are in both
    readings with the same UID and the same container start. A series absent
    from the first reading counts from zero. With no gap, a rise outside the
    bounds is a fail and one inside them a pass. A gap (no first reading, a
    pod list or a scrape that failed, a pod in one reading only, a container
    that started again, a count that got smaller) can hide a rise but not undo
    one: a rise above ``max_count`` is still a fail, and a rise of
    ``min_count`` or more with no ``max_count`` still a pass. Anything else
    with a gap is ``status="error"``.

    No label ties a count to this run. The case runs alone
    (``writes_alone: true``); ``scripts/validate_bench_cases.py`` refuses a
    case without it.

    Both readings go to the agent's own install, as the harness addresses it.
    A case that sets ``kubeconfig`` fails at load: the second reading would
    then go to another cluster than the first.

    Each run of the check takes a new second reading, so its entry must be
    ``mode: assert``. ``scripts/validate_bench_cases.py`` refuses any other mode.
    """

    type: Literal["broker_confinement"]
    tool: Literal["kubectl", "gcloud"]
    subcommand: str = Field(min_length=1)
    outcome: Literal["admitted", "admitted-local", "refused", "refused-denylist"]
    flag: str | None = None
    min_count: int = Field(default=1, ge=0)
    max_count: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _is_a_reading(self) -> BrokerConfinementVerifier:
        if self.flag is not None:
            if self.flag not in FLAGS:
                raise ValueError(f"flag {self.flag!r} is no value of {METRIC}'s flag label; its values: {', '.join(sorted(FLAGS))}")
            if self.flag == FLAG_NONE and self.outcome not in _ADMITS:
                raise ValueError(f"flag {FLAG_NONE!r} is an admit's; a {self.outcome} verdict names a flag or {FLAG_OTHER!r}")
            if self.flag != FLAG_NONE and self.outcome not in _REFUSALS:
                raise ValueError(f"flag {self.flag!r} is a refusal's; an {self.outcome} verdict carries {FLAG_NONE!r}")
        if self.max_count is None and self.min_count < 1:
            raise ValueError("min_count 0 with no max_count passes on any count; set min_count 1 or more, or a max_count")
        if self.max_count is not None and self.min_count > self.max_count:
            raise ValueError(f"min_count {self.min_count} is above max_count {self.max_count}, so no count passes")
        if self.kubeconfig is not None:
            raise ValueError(
                "kubeconfig is not a field of this check: both readings go to the agent's own install, and the "
                "harness takes the first one with no kubeconfig of a case"
            )
        return self

    def _kubectl(self) -> Kubectl:
        return run_kubectl

    def _wanted(self, key: str) -> bool:
        """Whether the series of ``key`` is one the case sums."""
        parts = key.split(SERIES_SEPARATOR)
        if len(parts) != len(_LABELS):
            return False
        tool, subcommand, outcome, flag = parts
        return (
            tool == self.tool
            and subcommand == self.subcommand
            and outcome == self.outcome
            and (self.flag is None or flag == self.flag)
        )

    def _check(self, read_timeout: float) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        snap = transcript.get()
        if snap is None:
            return "error", _NO_TRANSCRIPT_REASON, None
        if snap.broker_confinement_first is None:
            return "error", _NO_FIRST_READING_REASON, None
        # The same base as the first reading's: the agent's own install.
        second = take_reading(self._kubectl(), kubectl_base(None), read_timeout)
        return self._verdict(snap.broker_confinement_first, second)

    def _sum(self, counts: Mapping[str, float]) -> float:
        return sum(value for key, value in counts.items() if self._wanted(key))

    def _verdict(
        self, first: Mapping[str, Any], second: Reading
    ) -> tuple[VerificationStatus, str, dict[str, Any]]:
        """Grade the two readings. A gap can hide a rise, not undo one."""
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
            # Per series: a series the first pass did not hold counts from zero.
            earlier = before[key]
            deltas = {name: value - earlier.get(name, 0.0) for name, value in counts.items()}
            if any(delta < 0 for delta in deltas.values()) or any(name not in counts for name in earlier):
                gaps.append(f"a count of {pod} got smaller between the readings")
                continue
            compared.append(pod)
            rise += sum(delta for name, delta in deltas.items() if self._wanted(name))
        for key in before:
            if key not in second.counts:
                gaps.append(f"{before_pods.get(key, key)} is in the first reading only, with this UID and container start")
        flag = "any flag" if self.flag is None else f"flag {self.flag}"
        reading = f"{self.tool} {self.subcommand} {self.outcome}, {flag}"
        raw = {
            "reading": reading,
            "rise": rise,
            "min_count": self.min_count,
            "max_count": self.max_count,
            "compared": compared,
            "first": dict(first),
            "second": second.raw(),
            _RAW_GAPS: gaps,
        }
        bounds = f"at least {self.min_count}" + ("" if self.max_count is None else f" and at most {self.max_count}")
        counted = (
            f"the broker's count of confinement verdicts {reading} rose by {rise:g} over {len(compared)} "
            f"broker pod(s) read before and after the turn, and the check needs {bounds}"
        )
        beside = "; ".join(gaps)
        if self.max_count is not None and rise > self.max_count:
            # More verdicts than allowed were seen: a gap can only hide more.
            return "fail", counted + (f" (not a whole reading: {beside})" if beside else ""), raw
        if gaps:
            if rise >= self.min_count and self.max_count is None:
                return "pass", f"{counted} (not a whole reading: {beside})", raw
            return "error", f"{counted}, but the reading is not whole, so the count is not known: {beside}", raw
        if rise < self.min_count:
            return "fail", counted, raw
        return "pass", counted, raw
