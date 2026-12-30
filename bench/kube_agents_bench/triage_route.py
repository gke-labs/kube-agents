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

"""The ``triage_route`` check: did the watcher start the triage of an admitted alert itself.

With ``spec.harness.tuning.triage.watcherSubmit`` on, the operator renders ``TRIAGE_SUBMIT=true``
on the gateway pod's ``agent-api-auth`` container, where k8s-event-watcher runs. The watcher
then sends an admitted event to the Session KV server's triage gate rather than ``/inject``,
submits the triage run to the A2A gateway's trigger ingress itself, and reports the run's task
id back with ``/v1/triage-gate/{row}/started``. The store records that on the alert's
``intercepted_events`` row: ``triage_route`` is ``watcher`` and ``triage_task_id`` the task id
(``TRIAGE_ROUTE_WATCHER`` in ``agents/platform/scripts/session_kv_server.py``). A row the
watcher handed back with ``/legacy``, or that the store's 15-minute expiry took back from a watcher
that never reported a start, reads ``legacy``, and a row ``/inject`` wrote has no route.

This passes when every admitted row graded (below) reads ``watcher`` with a task id.
A row with no route or ``legacy`` is a fail naming it: the alert was triaged the old way.

The switch is read first, from the Deployment's spec rather than a shell in the pod. Off, or
set indirectly, is an error: the case grades the watcher's route, which an install with the
switch off does not have, and that is the install's configuration rather than a red.

The rows graded are every row in the namespace written since the namespace was created, plus
the rows of the pods in it now (joined by ``object_uid``). The stack creates the namespace on
apply, deletes it on destroy, and deletes a leftover one before it starts, so an earlier
repetition's rows predate it and stay out. A pod
replaced mid-run keeps its rows in: grading only the live pods would let a replacement's start
hide the first alert's old-way triage, a pass that should be a fail.
"""

import json
import os
import shlex
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from devops_bench.verification.base import VERIFIERS, VerificationStatus
from pydantic import Field

from kube_agents_bench.onboarding import DEFAULT_AGENT_NAMESPACE
from kube_agents_bench.oobe import DEFAULT_AGENT_DEPLOYMENT, agent_shell
from kube_agents_bench.triage_starts import (
    _kubectl,
    MAX_NAMED_SESSIONS,
    SESSION_KV_DB,
    admitted,
    read_planted_pods,
)
from kube_agents_bench.verifiers import _OnboardingPollVerifier
from kube_agents_bench.worker_trajectory import FALLBACK_PYTHON, HERMES_PYTHON

# The container the operator renders the switch on and the watcher runs in
# (platformagent_triage_watchers.go; the autoops-incident stack's agent_container).
WATCHER_CONTAINER = "agent-api-auth"
SWITCH_ENV = "TRIAGE_SUBMIT"
SWITCH_ON = "true"
# session_kv_server.py: TRIAGE_ROUTE_WATCHER, TRIAGE_ROUTE_LEGACY.
ROUTE_WATCHER = "watcher"
ROUTE_LEGACY = "legacy"
# The gate_record flag the store sets on a row the watcher handed back with
# /legacy while its queued alert post still runs: the row keeps route watcher
# and no task id until the store starts it, then moves to legacy; the flag is
# never cleared (#10634).
HANDED_BACK = "handed_back"
ROUTE_READ = "__TRIAGE_ROUTE_READ__"
# What read_switch returns for a switch set through valueFrom or envFrom.
SWITCH_INDIRECT = "indirect"
# session_kv_server.py: STALL_LEDGER_REASON, DRIFT_LEDGER_REASON. The stall watch and the
# drift detector keep their own rows in intercepted_events, always through /inject; they say
# nothing about the event watcher's submit, so the read leaves them out, as the store's own
# event-ledger read does.
LEDGER_ONLY_REASONS = ("ControllerStall", "OutOfBandChange")

# Prints the event watcher's ledger rows for the given pod UIDs in the namespace with their
# route columns (not the stall watch's or the drift detector's, LEDGER_ONLY_REASONS). A
# store that is missing, lacks the table or the route columns (a store from before the triage
# gate), or a sqlite failure, is printed as an error rather than raised.
_READ_SCRIPT = """
import json, os, sqlite3, sys
kv_db, sentinel, namespace, since = sys.argv[1:5]
uids = sys.argv[5:]
HANDED_BACK = "handed_back"
LEDGER_ONLY_REASONS = ("ControllerStall", "OutOfBandChange")
kv_db = os.environ.get("SESSION_KV_DB_PATH") or kv_db
COLUMNS = ("id", "object_uid", "workload", "reason", "notified", "delivery_error", "session_id",
           "triage_route", "triage_task_id", "created_at")
out = {"rows": [], "error": None}
try:
    if not os.path.exists(kv_db):
        raise FileNotFoundError("no such store: " + kv_db)
    kv = sqlite3.connect("file:" + kv_db + "?mode=ro", uri=True, timeout=10)
    have = {r[1] for r in kv.execute("PRAGMA table_info(intercepted_events)")}
    if not have:
        raise LookupError(kv_db + " has no intercepted_events table")
    missing = [c for c in COLUMNS if c not in have]
    if missing:
        raise LookupError(kv_db + " intercepted_events lacks " + ", ".join(missing) + " (a store without the triage gate)")
    # gate_record is read for its handed_back flag alone; nothing else in it leaves the pod.
    gated = "gate_record" in have
    select = COLUMNS + (("gate_record",) if gated else ())
    # created_at is the store's CURRENT_TIMESTAMP, "YYYY-MM-DD HH:MM:SS" in UTC, as since is.
    for row in kv.execute(
            "SELECT " + ", ".join(select) + " FROM intercepted_events"
            " WHERE namespace = ? AND reason NOT IN (%s) AND (created_at >= ? OR object_uid IN (%s))"
            " ORDER BY id"
            % (",".join("?" for _ in LEDGER_ONLY_REASONS), ",".join("?" for _ in uids)),
            [namespace, *LEDGER_ONLY_REASONS, since] + uids):
        rec = dict(zip(COLUMNS, row))
        handed_back = False
        if gated and row[-1]:
            try:
                record = json.loads(row[-1])
                handed_back = isinstance(record, dict) and record.get(HANDED_BACK) is True
            except ValueError:
                pass
        rec[HANDED_BACK] = handed_back
        out["rows"].append(rec)
except (OSError, LookupError, sqlite3.Error) as exc:
    out["error"] = str(exc)
print(sentinel + json.dumps(out))
"""


def read_switch(timeout: float) -> str | None:
    """``TRIAGE_SUBMIT`` as the gateway Deployment's spec sets it on the watcher's container:
    its value (``""`` when unset), ``SWITCH_INDIRECT`` when only ``valueFrom`` or an ``envFrom``
    could set it, which the spec does not resolve, or ``None`` if the spec could not be read."""
    deployment = os.environ.get("AGENT_DEPLOYMENT", DEFAULT_AGENT_DEPLOYMENT)
    proc = _kubectl(
        [
            "kubectl",
            "get",
            f"deployment/{deployment}",
            "-n",
            os.environ.get("AGENT_NAMESPACE", DEFAULT_AGENT_NAMESPACE),
            "-o",
            "json",
        ],
        timeout,
    )
    if proc is None or proc.returncode != 0:
        return None
    try:
        doc = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(doc, dict):
        return None
    return switch_value(doc)


def switch_value(deployment: dict[str, Any]) -> str:
    """``TRIAGE_SUBMIT`` on the watcher's container in a Deployment, as ``read_switch`` returns it.

    The operator renders ``agent-api-auth`` as a native sidecar, under ``initContainers``; both
    lists are searched. A literal ``env`` entry wins over ``envFrom``, as in Kubernetes."""
    spec = ((deployment.get("spec") or {}).get("template") or {}).get("spec") or {}
    container: dict[str, Any] = {}
    for c in [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]:
        if isinstance(c, dict) and c.get("name") == WATCHER_CONTAINER:
            container = c
            break
    for entry in container.get("env") or []:
        if isinstance(entry, dict) and entry.get("name") == SWITCH_ENV:
            # EnvVar.Value is omitempty: a literal "" comes back as a bare name.
            if entry.get("valueFrom") is not None:
                return SWITCH_INDIRECT
            return str(entry.get("value") or "")
    if container.get("envFrom"):
        return SWITCH_INDIRECT
    return ""


def read_namespace_created(namespace: str, timeout: float) -> str | None:
    """When ``namespace`` was created, as the store writes ``created_at`` ("YYYY-MM-DD HH:MM:SS",
    UTC), or ``None`` if it could not be read. The two clocks differ (the API server's, the agent
    node's), but a run's alert comes minutes after its namespace, once the planted pod has backed
    off and settled, so seconds of skew cannot move a run's row before it."""
    proc = _kubectl(
        [
            "kubectl",
            "get",
            "namespace",
            namespace,
            "-o",
            "jsonpath={.metadata.creationTimestamp}",
        ],
        timeout,
    )
    if proc is None or proc.returncode != 0:
        return None
    return store_time(proc.stdout.strip())


def store_time(rfc3339: str) -> str | None:
    """An API server timestamp ("2026-01-02T03:04:05Z") in the store's form, or ``None``."""
    try:
        when = datetime.strptime(rfc3339, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return when.strftime("%Y-%m-%d %H:%M:%S")


def read_command(namespace: str, since: str, uids: list[str]) -> str:
    """The ``sh -c`` line that runs the read in the agent container."""
    args = " ".join(
        shlex.quote(a) for a in [SESSION_KV_DB, ROUTE_READ, namespace, since, *uids]
    )
    return (
        f'PY={shlex.quote(HERMES_PYTHON)}; [ -x "$PY" ] || PY={shlex.quote(FALLBACK_PYTHON)}; '
        f'"$PY" -c {shlex.quote(_READ_SCRIPT)} {args}'
    )


def read_routes(
    shell: Callable[[str, float], str],
    namespace: str,
    since: str,
    uids: list[str],
    timeout: float,
) -> dict[str, Any] | None:
    """The ledger rows in ``namespace`` written at or after ``since`` or for ``uids``, with their
    routes, or ``None`` if the read did not run."""
    reply = shell(read_command(namespace, since, uids), timeout)
    marker = reply.rfind(ROUTE_READ)
    if marker < 0:
        return None
    try:
        parsed = json.loads(reply[marker + len(ROUTE_READ) :])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("rows"), list):
        return None
    return parsed


def started_by_watcher(row: dict[str, Any]) -> bool:
    """Whether the store recorded the watcher's own start for the row: its route and a task id,
    and not a row the watcher handed back."""
    return (
        row.get("triage_route") == ROUTE_WATCHER
        and bool(row.get("triage_task_id"))
        and not row.get(HANDED_BACK)
    )


def verdict(
    pods: dict[str, str], read: dict[str, Any], namespace: str, min_alerts: int
) -> tuple[VerificationStatus, str, dict[str, Any]]:
    """Grade one read. Pure, so the tests drive it without a pod."""
    rows = read.get("rows") or []
    taken = [r for r in rows if admitted(r)]
    # min_alerts counts the live pods that alerted. A gone pod's or another object's row is
    # graded below but never stands in for a live pod's alert.
    alerted = {r.get("object_uid") for r in taken if r.get("object_uid") in pods}
    started = [r for r in taken if started_by_watcher(r)]
    other = [r for r in taken if not started_by_watcher(r)]
    raw: dict[str, Any] = {
        "pods": len(pods),
        "rows": len(rows),
        "admitted": len(taken),
        "pods_alerted": len(alerted),
        "watcher_started": len(started),
        "task_ids": [r.get("triage_task_id") for r in started],
        "other_routes": [
            {
                "id": r.get("id"),
                "route": r.get("triage_route") or "",
                "task_id": r.get("triage_task_id") or "",
                "handed_back": bool(r.get(HANDED_BACK)),
            }
            for r in other
        ],
    }
    if len(pods) < min_alerts:
        return (
            "error",
            (
                f"{namespace} holds {len(pods)} pod(s), fewer than min_alerts ({min_alerts}): the stack did not "
                "plant the incident, or something deleted its pods"
            ),
            raw,
        )
    if len(alerted) < min_alerts:
        return (
            "error",
            (
                f"only {len(alerted)} of the {len(pods)} pods in {namespace} have an admitted alert in the ledger "
                f"({len(rows)} row(s), {len(rows) - len(taken)} refused), fewer than min_alerts ({min_alerts}): "
                "the plant did not raise the alert, or the daemon refused it against its daily Warning alert limit"
            ),
            raw,
        )
    if other:
        named = ", ".join(
            f"row {r.get('id')} ({describe_route(r)})"
            for r in other[:MAX_NAMED_SESSIONS]
        )
        more = (
            f" and {len(other) - MAX_NAMED_SESSIONS} more"
            if len(other) > MAX_NAMED_SESSIONS
            else ""
        )
        return (
            "fail",
            (
                f"{len(other)} of {len(taken)} admitted alerts for the pods in {namespace} were not started by the "
                f"watcher: {named}{more}"
            ),
            raw,
        )
    return (
        "pass",
        (
            f"all {len(taken)} admitted alerts for {len(alerted)} pod(s) in {namespace} were started by the watcher "
            f"(task ids {', '.join(str(t) for t in raw['task_ids'][:MAX_NAMED_SESSIONS])})"
        ),
        raw,
    )


def describe_route(row: dict[str, Any]) -> str:
    """What a row that the watcher did not start says about why, in a fail's words."""
    route = row.get("triage_route") or ""
    # The flag stays set after the store starts the row (route legacy); on
    # route watcher it means the start still waits on the alert's post.
    if row.get(HANDED_BACK) and route == ROUTE_WATCHER:
        return (
            "handed back: the watcher returned it with /legacy and the store starts its own triage once "
            "the alert's queued post ends; not a watcher-route run"
        )
    if route == ROUTE_LEGACY:
        return (
            "legacy: the watcher handed it back with /legacy (the gateway refused or never answered, or the "
            "alert had no thread the gateway holds), or never reported a start and the store's "
            "15-minute expiry took it; either way the store started its own triage"
        )
    if route == ROUTE_WATCHER:
        return "route watcher but no task id"
    if not route:
        return "no route: the store started it from /inject"
    return f"route {route!r}"


@VERIFIERS.register("triage_route")
class TriageRouteVerifier(_OnboardingPollVerifier):
    """Passes when at least ``min_alerts`` live pods in ``namespace`` have an admitted alert and
    every admitted row graded (the namespace's since it was created, and the live pods') records
    the watcher's own start: route ``watcher`` and a task id.

    Converges: the watcher reports the start after its submit, up to about 46 seconds after the
    alert. An admitted row with any other route is a fail naming it. The switch off or set
    indirectly on the install, the Deployment's spec, the pods or the Session KV store
    unreadable, a store without the route columns, or fewer than ``min_alerts`` pods or admitted
    alerts, is ``status="error"``.
    """

    type: Literal["triage_route"]
    namespace: str = Field(min_length=1)
    min_alerts: int = Field(default=1, ge=1)

    def _check(
        self, read_timeout: float
    ) -> tuple[VerificationStatus, str, dict[str, Any] | None]:
        switch = read_switch(read_timeout)
        if switch is None:
            return (
                "error",
                "the gateway Deployment's spec could not be read (kubectl get deployment failed)",
                None,
            )
        if switch == SWITCH_INDIRECT:
            return (
                "error",
                (
                    f"{SWITCH_ENV} on the {WATCHER_CONTAINER} container is set indirectly (valueFrom or envFrom), so "
                    "whether the watcher submits is unknown"
                ),
                None,
            )
        if switch != SWITCH_ON:
            return (
                "error",
                (
                    f"{SWITCH_ENV} is {switch or 'unset'} on the {WATCHER_CONTAINER} container: this install has "
                    "spec.harness.tuning.triage.watcherSubmit off, and the case grades the watcher's own submit"
                ),
                None,
            )
        pods = read_planted_pods(self.namespace, read_timeout)
        if pods is None:
            return (
                "error",
                f"the pods in {self.namespace} could not be listed (kubectl get pods failed)",
                None,
            )
        since = read_namespace_created(self.namespace, read_timeout)
        if since is None:
            return (
                "error",
                f"when {self.namespace} was created could not be read (kubectl get namespace failed)",
                None,
            )
        read = read_routes(
            agent_shell, self.namespace, since, sorted(pods), read_timeout
        )
        if read is None:
            return (
                "error",
                "the agent pod's Session KV store could not be read (kubectl exec failed or the command did not run)",
                None,
            )
        if read.get("error"):
            return (
                "error",
                f"the Session KV store could not be read: {read['error']}",
                read,
            )
        return verdict(pods, read, self.namespace, self.min_alerts)
