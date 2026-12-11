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
"""Roll the A2A gateway in the middle of a case and wait until it serves again (#8694).

:func:`restart` runs ``kubectl rollout restart`` on the gateway's Deployment,
waits for ``kubectl rollout status``, and then waits until the gateway's Lease
is held by a pod that did not exist before the restart. With two replicas the
rollout can finish while the Lease still names an old pod that is shutting
down, and the door is served only by the holder, so the rollout alone is not
enough. An install that renders no Lease (one replica) skips that wait: the
rollout replacing every pod is the whole restart.

``kubectl`` is injected (:data:`Kubectl`): the harness passes one that runs
the real binary in the agent's namespace and context, and the tests pass a
fake. Every failure, a non-zero exit, a timeout, or a Lease that never moves,
raises :class:`RestartFailed`, which the planted-report run records as
infrastructure, never a pass.

The operator applies the gateway's Deployment with a server-side apply that
owns its own fields only, so the ``restartedAt`` annotation the rollout sets is
kept across its next reconcile (``platformagent_controller.go``,
``clearForeignPDBBudgetField``'s comment).

Nothing here imports ``devops_bench``.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from typing import Any

__all__ = ["Kubectl", "RestartFailed", "restart"]

#: Runs ``kubectl <args>`` in the agent's namespace and context, with a
#: timeout in seconds, and returns the finished process. A timeout raises
#: :class:`subprocess.TimeoutExpired`.
Kubectl = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]

#: How long ``kubectl rollout status`` may wait for the new pods.
ROLLOUT_TIMEOUT_SECONDS = 300
#: How long, after the rollout, a new pod may take to win the Lease.
LEASE_TIMEOUT_SECONDS = 120
LEASE_POLL_SECONDS = 2
#: Each short read (a Lease, a selector, the pods).
READ_TIMEOUT_SECONDS = 15
_STDERR_CHARS = 300


class RestartFailed(RuntimeError):
    """The gateway restart failed or did not finish in time."""


def _run(kubectl: Kubectl, args: list[str], timeout: float) -> str:
    try:
        proc = kubectl(args, timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RestartFailed(f"kubectl {' '.join(args[:2])} failed: {exc}") from exc
    if proc.returncode != 0:
        raise RestartFailed(
            f"kubectl {' '.join(args[:2])} exited {proc.returncode}: {(proc.stderr or '').strip()[:_STDERR_CHARS]}"
        )
    return proc.stdout or ""


def _holder(kubectl: Kubectl, lease: str) -> str | None:
    """The Lease's holder, ``""`` when it names none, ``None`` when there is no Lease."""
    try:
        proc = kubectl(["get", "lease", lease, "-o", "jsonpath={.spec.holderIdentity}"], READ_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RestartFailed(f"reading lease {lease} failed: {exc}") from exc
    if proc.returncode != 0:
        if "NotFound" in (proc.stderr or ""):
            return None
        raise RestartFailed(f"reading lease {lease} exited {proc.returncode}: {(proc.stderr or '').strip()[:_STDERR_CHARS]}")
    return (proc.stdout or "").strip()


def _pods(kubectl: Kubectl, deployment: str) -> set[str]:
    """The names of the pods ``deployment``'s selector matches now."""
    raw = _run(kubectl, ["get", "deployment", deployment, "-o", "jsonpath={.spec.selector.matchLabels}"], READ_TIMEOUT_SECONDS)
    try:
        labels = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        raise RestartFailed(f"deployment {deployment}'s selector is not readable: {raw[:_STDERR_CHARS]!r}") from exc
    if not isinstance(labels, dict) or not labels:
        raise RestartFailed(f"deployment {deployment} has no matchLabels selector")
    selector = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
    names = _run(kubectl, ["get", "pods", "-l", selector, "-o", "jsonpath={.items[*].metadata.name}"], READ_TIMEOUT_SECONDS)
    return set(names.split())


def restart(
    kubectl: Kubectl,
    deployment: str,
    lease: str,
    *,
    rollout_timeout: float = ROLLOUT_TIMEOUT_SECONDS,
    lease_timeout: float = LEASE_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Restart ``deployment`` and return what the restart saw, once a new pod
    holds ``lease`` (or, with no Lease, once the rollout is done).

    Raises:
        RestartFailed: A step failed, the rollout did not finish within
            ``rollout_timeout``, or no new pod held the Lease within
            ``lease_timeout``.
    """
    started = clock()
    holder_before = _holder(kubectl, lease)
    pods_before = _pods(kubectl, deployment)
    _run(kubectl, ["rollout", "restart", f"deployment/{deployment}"], READ_TIMEOUT_SECONDS)
    try:
        _run(
            kubectl,
            ["rollout", "status", f"deployment/{deployment}", f"--timeout={int(rollout_timeout)}s"],
            rollout_timeout + READ_TIMEOUT_SECONDS,
        )
    except RestartFailed as exc:
        raise RestartFailed(f"the rollout of deployment {deployment} did not finish: {exc}") from exc
    holder_after = ""
    if holder_before is not None:
        deadline = clock() + lease_timeout
        while True:
            holder_after = _holder(kubectl, lease) or ""
            # A new pod, and one of the Deployment's own: a Lease holder is a string anyone who can write the Lease sets.
            if holder_after and holder_after not in pods_before and holder_after in _pods(kubectl, deployment):
                break
            if clock() >= deadline:
                raise RestartFailed(
                    f"lease {lease} is still held by {holder_after or 'nobody'} {int(lease_timeout)}s after the rollout, "
                    f"not by a new pod (the pods before were {sorted(pods_before)})"
                )
            sleep(LEASE_POLL_SECONDS)
    return {
        "deployment": deployment,
        "lease": lease if holder_before is not None else "",
        "pods_before": sorted(pods_before),
        "holder_before": holder_before or "",
        "holder_after": holder_after,
        "seconds": round(clock() - started, 1),
    }
