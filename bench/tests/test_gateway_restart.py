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
"""Rolling the gateway mid-case (#8694): :mod:`kube_agents_bench.gateway_restart`."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field

import pytest

from kube_agents_bench import gateway_restart

DEPLOYMENT = "platform-agent-a2a-gateway"
LEASE = "platform-agent-a2a-gateway"
OLD = ["gw-old-a", "gw-old-b"]


def _done(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["kubectl"], returncode=returncode, stdout=stdout, stderr=stderr)


@dataclass
class _Kubectl:
    """A scripted kubectl: the Lease holder read in turn from ``holders``, the
    old pods before the restart, and a failure injected at a named step."""

    holders: list[str] = field(default_factory=lambda: ["gw-old-a", "gw-old-a", "gw-new-x"])
    #: The pods the selector matches once the rollout has started.
    pods_after: list[str] = field(default_factory=lambda: ["gw-new-x", "gw-new-y"])
    no_lease: bool = False
    fail: str = ""
    raise_timeout: str = ""
    calls: list[list[str]] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)

    def __call__(self, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        self.timeouts.append(timeout)
        step = " ".join(args[:2])
        if self.raise_timeout and step == self.raise_timeout:
            raise subprocess.TimeoutExpired(cmd=args, timeout=timeout)
        if self.fail and step == self.fail:
            return _done(returncode=1, stderr=f"error: {step} failed")
        if args[:2] == ["get", "lease"]:
            if self.no_lease:
                return _done(returncode=1, stderr='Error from server (NotFound): leases "x" not found')
            return _done(self.holders.pop(0) if len(self.holders) > 1 else self.holders[0])
        if args[:2] == ["get", "deployment"]:
            return _done('{"app.kubernetes.io/component":"a2a-gateway","app.kubernetes.io/instance":"platform-agent"}')
        if args[:2] == ["get", "pods"]:
            rolled = any(call[:2] == ["rollout", "restart"] for call in self.calls)
            return _done(" ".join(self.pods_after if rolled else OLD))
        return _done()


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _restart(kubectl: _Kubectl, clock: _Clock | None = None, **kwargs):
    clock = clock or _Clock()
    return gateway_restart.restart(kubectl, DEPLOYMENT, LEASE, sleep=clock.sleep, clock=clock, **kwargs)


def test_it_rolls_the_deployment_waits_for_the_rollout_and_then_for_a_new_lease_holder():
    kubectl = _Kubectl()
    got = _restart(kubectl)
    steps = [" ".join(call[:2]) for call in kubectl.calls]
    assert steps.index("rollout restart") < steps.index("rollout status") < len(steps) - 1
    assert ["rollout", "restart", f"deployment/{DEPLOYMENT}"] in kubectl.calls
    status = next(call for call in kubectl.calls if call[:2] == ["rollout", "status"])
    assert status[-1] == f"--timeout={gateway_restart.ROLLOUT_TIMEOUT_SECONDS}s"
    # The process timeout sits above kubectl's own, so kubectl's verdict is the one read.
    assert kubectl.timeouts[kubectl.calls.index(status)] > gateway_restart.ROLLOUT_TIMEOUT_SECONDS
    assert got["holder_before"] == "gw-old-a" and got["holder_after"] == "gw-new-x"
    assert got["pods_before"] == sorted(OLD) and got["lease"] == LEASE
    # The pods were read through the Deployment's own selector.
    pods = next(call for call in kubectl.calls if call[:2] == ["get", "pods"])
    assert pods[3] == "app.kubernetes.io/component=a2a-gateway,app.kubernetes.io/instance=platform-agent"


def test_a_lease_still_on_an_old_pod_after_the_wait_fails_the_restart():
    kubectl = _Kubectl(holders=["gw-old-a", "gw-old-b"])
    with pytest.raises(gateway_restart.RestartFailed, match="still held by gw-old-b"):
        _restart(kubectl, lease_timeout=10)


def test_a_lease_held_by_nobody_after_the_rollout_is_waited_on_not_taken():
    kubectl = _Kubectl(holders=["gw-old-a", "", "", "gw-new-x"])
    assert _restart(kubectl)["holder_after"] == "gw-new-x"


@pytest.mark.parametrize("step", ["rollout restart", "rollout status", "get deployment", "get pods"])
def test_a_step_that_fails_fails_the_restart(step):
    with pytest.raises(gateway_restart.RestartFailed):
        _restart(_Kubectl(fail=step))


def test_a_kubectl_that_times_out_fails_the_restart():
    with pytest.raises(gateway_restart.RestartFailed, match="rollout status"):
        _restart(_Kubectl(raise_timeout="rollout status"))


def test_a_lease_read_that_fails_other_than_not_found_fails_the_restart():
    with pytest.raises(gateway_restart.RestartFailed, match="reading lease"):
        _restart(_Kubectl(fail="get lease"))


def test_a_lease_holder_that_is_not_one_of_the_deployments_pods_is_not_taken():
    # A Lease holder is a string anyone who can write the Lease sets.
    kubectl = _Kubectl(holders=["gw-old-a", "somebody-else"])
    with pytest.raises(gateway_restart.RestartFailed, match="still held by somebody-else"):
        _restart(kubectl, lease_timeout=10)


def test_an_install_with_no_lease_needs_only_the_rollout():
    kubectl = _Kubectl(no_lease=True)
    got = _restart(kubectl)
    assert got["lease"] == "" and got["holder_after"] == ""
    assert sum(call[:2] == ["get", "lease"] for call in kubectl.calls) == 1
