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

"""The triage watchers' submit switch a case turns on, for ``hack/ci-eval-pr.sh`` and by hand.

A case whose precondition is an install with
``spec.harness.tuning.triage.watcherSubmit`` on declares ``watcher_submit: true``.
The switch is install-wide: no tier, profile or namespace narrows it. So the
runner runs such a case alone, after every other unit, turns the switch on for
the case's repetitions, then turns it off and reads the install back before the
run goes on.

The switch is a chart value, not a CR edit. The chart renders the CR field and
the ``triage`` AgentProfile from ``platformAgent.harness.tuning.triage.watcherSubmit``
(VALUE), and owns the profile's reserved name, so a CR patch would render no
profile and the next ``helm upgrade`` would revert it. ``apply`` and ``restore``
each run one command, ``helm upgrade <release> <chart> --reuse-values --set
VALUE=true|false``. ``--reuse-values`` keeps every value the deploy passed, so the
helper never reads or re-sends the release's values. It never runs ``helm get``,
``helm template``, ``--dry-run`` or ``--debug``, and it sends helm's own output
to /dev/null: the release carries credentials, and a failed upgrade can print
rendered objects. On a failure it logs helm's exit code and the release's status
word from ``helm history``, whose JSON has no values and no manifest.

Before either upgrade the release must be the one this checkout's chart made.
The deploy stamps the chart tree's digest into the release description
(DESCRIPTION_PREFIX, ``hack/ci-env.sh`` ``chart_digest``), and the helper's own
upgrades stamp the same, so the newest stamped revision's description is
compared with the digest of the chart it is about to install (newest stamped,
because helm replaces a failed upgrade's description with its error). The chart's version is no help
here: it does not change from commit to commit. A release that is mid-upgrade
(``pending-*``) or whose digest differs is a failed precondition (exit 1),
recorded as infrastructure. A release whose last upgrade failed is upgraded
over by ``restore`` (that is how a crashed run's revision is put right), and
refused by ``apply``.

``restore`` reads the install first and runs helm only when the switch shows on
any of READ_BACKS: the CR field true, the ``triage`` AgentProfile present, the
``triage-watchers`` identity in the operator's identity map, or the gateway's
``agent-api-auth`` container with TRIAGE_SUBMIT or the watchers' bus-token
mount. Eval installs never set the value, so on every lease start the restore
is a read and nothing else. After an upgrade it waits for the operator to
render the gateway, for every workload in ROLLING_WORKLOADS to take its new
template and finish its rollout, and reads all four back; any one still on, or a
rollout that times out, is a failure the runner stops on.

Both upgrades are bounded (``--wait --timeout``, never ``--atomic``, whose
rollback would run a second upgrade nobody asked for), and both check the blast
radius: every Deployment and StatefulSet in the namespace and in the profiles
namespace beside it keeps its generation, its pods and their restart counts,
except what the switch rolls (ROLLING_WORKLOADS: the gateway, the A2A gateway,
the auth callout and the bus), and the triage
profile's own warm pools (TRIAGE_POOL_PREFIX). A change anywhere else is a
failure.

An install whose PlatformAgent CRD has no such field, or whose chart does not
read the value, is told apart before anything is upgraded: ``apply`` exits
EXIT_UNSUPPORTED, and the runner runs the case on the install as it is, graded,
as ``scope_hold.py`` does for its field.

Subcommands, each exiting 1 with the reason on stderr:

``cases <task.yaml>...``
    The name of each task that declares the key, one a line.
``apply --context <ctx> --namespace <ns> --name <cr> --release <r> --chart <dir> --chart-digest <d>``
    Turn the switch on and wait until it is in effect; EXIT_UNSUPPORTED, having
    upgraded nothing, when the install cannot express it.
``restore`` (same flags)
    Turn the switch off when any read-back shows it on, then read all of them back.

By hand, for the eval-driven loop (``.agents/rules/eval_driven_development.md``)::

    cd bench
    D="$(bash -c '. ../hack/ci-env.sh >/dev/null; chart_digest ../charts/kube-agents')"
    python -m kube_agents_bench.watcher_submit apply --context "$CTX" --namespace kubeagents-system \\
        --name platform-agent --release kube-agents --chart ../charts/kube-agents --chart-digest "$D"
    uv run devops-bench ./tasks/<id> --agent-type kubeagents
    python -m kube_agents_bench.watcher_submit restore (the same flags)
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

KEY = "watcher_submit"
# The chart value, and the CR field it renders.
VALUE = "platformAgent.harness.tuning.triage.watcherSubmit"
CR_FIELD = ("spec", "harness", "tuning", "triage", "watcherSubmit")
CRD_NAME = "platformagents.kubeagents.x-k8s.io"
# What the switch renders, each read back after a restore (cheetah's 2b chart
# change and #10110): the profile the chart makes only while the value is on,
# the bus principal the operator adds to the identity map, and the gateway
# container's env and token mount.
PROFILE_NAME = "triage"
IDENTITY_USER = "triage-watchers"
AUTHMAP_SUFFIX = "-a2a-authmap"
GATEWAY_SUFFIX = "-gateway"
GATEWAY_CONTAINER = "agent-api-auth"
SUBMIT_ENV = "TRIAGE_SUBMIT"
BUS_TOKEN_VOLUME = "a2a-bus-agent-api-auth-token"
READ_BACKS = ("cr-field", "profile", "identity", "gateway")
# The profiles namespace beside the install's, where the operator runs each
# profile's warm pools (agentprofile-<profile>-<tier>), and the triage
# profile's own pools, which come and go with the switch.
PROFILES_NAMESPACE_SUFFIX = "-profiles"
PROFILES_KEY = "profiles:"
TRIAGE_POOL_PREFIX = "agentprofile-triage-"
# The workloads the switch rolls, by suffix on the CR's name; every other
# Deployment and StatefulSet in the namespace must come through untouched.
# What a change of the switch rolls, as the CRD field's own text (#10110) says:
# the gateway (agent-api-auth's bus-token mount and TRIAGE_SUBMIT), the A2A
# gateway (the trigger ingress's event kinds and thread sources as env), the
# auth callout (its extra token audience), and the bus, whose nats.conf gains
# or loses the watchers' stream crossings and whose pod template carries that
# render's hash (a2a-config-hash). By kind and suffix on the CR's name. The
# operator's goldens normalise that hash, so they show the bus unchanged; do
# not read the set off them.
ROLLING_WORKLOADS = (
    ("deployment", GATEWAY_SUFFIX),
    ("deployment", "-a2a-gateway"),
    ("deployment", "-a2a-callout"),
    ("statefulset", "-a2a-nats"),
)
# Stamped on each release revision by the deploy and by this helper.
DESCRIPTION_PREFIX = "chart-digest="
DEPLOYED, FAILED = "deployed", "failed"
# How far back `helm history` is read for the digest a failed revision lacks.
HISTORY_MAX = 10
# helm's own bound on an upgrade, then the operator's render of the gateway,
# then its rollout.
HELM_TIMEOUT = "10m"
HELM_PROCESS_TIMEOUT_SECONDS = 11 * 60
SETTLE_SECONDS = 300
POLL_SECONDS = 10
ROLLOUT_TIMEOUT = "600s"
ROLLOUT_PROCESS_TIMEOUT_SECONDS = 660
REQUEST_TIMEOUT = "30s"
PROCESS_TIMEOUT_SECONDS = 60
EXIT_UNSUPPORTED = 3


class WatcherSubmitError(Exception):
    pass


Runner = Callable[..., subprocess.CompletedProcess]


def validate(value: Any, where: str = KEY) -> bool:
    """The declared switch, checked: a bare true is the only value."""
    if value is not True:
        raise WatcherSubmitError(
            f"{where}: '{KEY}:' must be a bare true, got {value!r}"
        )
    return True


def declares(task_yaml: Path) -> bool:
    """Whether a task declares the switch."""
    # Imported here: `apply` and `restore` run under a bare python3 in the EXIT
    # trap and the lease preflight, where PyYAML may not be installed.
    import yaml

    try:
        doc = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise WatcherSubmitError(f"{task_yaml}: {exc}") from exc
    if not isinstance(doc, dict):
        raise WatcherSubmitError(
            f"{task_yaml}: expected a YAML mapping at the top level"
        )
    if KEY not in doc:
        return False
    return validate(doc[KEY], str(task_yaml))


def crd_declares_field(crd: dict[str, Any]) -> bool:
    """Whether a served version of the PlatformAgent CRD has the switch."""
    for version in (crd.get("spec") or {}).get("versions") or []:
        if not version.get("served"):
            continue
        node = (version.get("schema") or {}).get("openAPIV3Schema") or {}
        for part in CR_FIELD:
            node = (node.get("properties") or {}).get(part) or {}
        if node:
            return True
    return False


def chart_reads_value(chart: Path) -> bool:
    """Whether any template of the chart reads the value (inert until it does)."""
    leaf = VALUE.rsplit(".", 1)[1]
    return any(
        leaf in p.read_text(encoding="utf-8", errors="replace")
        for p in (chart / "templates").rglob("*")
        if p.is_file()
    )


def cr_field_on(cr: dict[str, Any]) -> bool:
    node: Any = cr
    for part in CR_FIELD:
        node = node.get(part) if isinstance(node, dict) else None
    return node is True


def identity_in_map(configmaps: dict[str, Any], name: str) -> bool:
    """Whether any shard of <name>-a2a-authmap names the watchers' principal."""
    prefix = name + AUTHMAP_SUFFIX
    needle = json.dumps(IDENTITY_USER)
    for cm in configmaps.get("items") or []:
        cm_name = (cm.get("metadata") or {}).get("name") or ""
        if cm_name != prefix and not (
            cm_name.startswith(prefix + "-") and cm_name[len(prefix) + 1 :].isdigit()
        ):
            continue
        if any(
            isinstance(v, str) and needle in v for v in (cm.get("data") or {}).values()
        ):
            return True
    return False


def gateway_container(deployment: dict[str, Any]) -> dict[str, Any] | None:
    spec = ((deployment.get("spec") or {}).get("template") or {}).get("spec") or {}
    for container in spec.get("containers") or []:
        if container.get("name") == GATEWAY_CONTAINER:
            return container
    return None


def gateway_on(deployment: dict[str, Any]) -> bool:
    """Whether agent-api-auth carries TRIAGE_SUBMIT or the watchers' bus token."""
    container = gateway_container(deployment) or {}
    env = {e.get("name") for e in container.get("env") or []}
    mounts = {m.get("name") for m in container.get("volumeMounts") or []}
    return SUBMIT_ENV in env or BUS_TOKEN_VOLUME in mounts


def runner(prefix: list[str], timeout: int, request_timeout: bool = False) -> Runner:
    """A command runner. With `request_timeout`, each kubectl request is bounded too,
    except `rollout status`, a watch that ROLLOUT_TIMEOUT bounds instead."""

    def run(*args: str) -> subprocess.CompletedProcess:
        bound = (
            [f"--request-timeout={REQUEST_TIMEOUT}"]
            if request_timeout and args[:1] != ("rollout",)
            else []
        )
        cmd = [*prefix, *bound, *args]
        try:
            return subprocess.run(
                cmd, capture_output=True, text=True, check=False, timeout=timeout
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return subprocess.CompletedProcess(cmd, 1, "", str(exc))

    return run


def helm_upgrade_runner(
    context: str, namespace: str
) -> Callable[[str, Path, bool, str], int]:
    """The one helm upgrade, with its output discarded: only the exit code comes back."""

    def upgrade(release: str, chart: Path, on: bool, description: str) -> int:
        cmd = [
            "helm", "upgrade", release, str(chart),
            "--kube-context", context, "--namespace", namespace,
            "--reuse-values", "--set", f"{VALUE}={'true' if on else 'false'}",
            "--description", description,
            "--wait", "--timeout", HELM_TIMEOUT,
        ]  # fmt: skip
        try:
            return subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=HELM_PROCESS_TIMEOUT_SECONDS,
            ).returncode
        except (OSError, subprocess.TimeoutExpired):
            return 1

    return upgrade


class Install:
    """The reads and the one write the helper makes, behind seams the tests replace."""

    def __init__(
        self,
        kubectl: Runner,
        helm: Runner,
        upgrade: Callable[[str, Path, bool, str], int],
        name: str,
        release: str,
        profiles_kubectl: Runner | None = None,
    ) -> None:
        self.kubectl, self.helm, self.upgrade, self.name, self.release = (
            kubectl,
            helm,
            upgrade,
            name,
            release,
        )
        # The same kubectl in the profiles namespace (<ns>-profiles), where the
        # operator runs each profile's warm-pool Deployments.
        self.profiles_kubectl = profiles_kubectl

    def get_json(self, *args: str, missing_ok: bool = False) -> dict[str, Any] | None:
        result = self.kubectl("get", *args, "-o", "json")
        if result.returncode != 0:
            if missing_ok and "NotFound" in (result.stderr or ""):
                return None
            raise WatcherSubmitError(
                f"kubectl get {' '.join(args)}: {(result.stderr or '').strip() or 'failed'}"
            )
        try:
            doc = json.loads(result.stdout)
        except ValueError as exc:
            raise WatcherSubmitError(
                f"kubectl get {' '.join(args)}: not JSON: {exc}"
            ) from exc
        if not isinstance(doc, dict):
            raise WatcherSubmitError(f"kubectl get {' '.join(args)}: not a JSON object")
        return doc

    def revisions(self) -> list[dict[str, Any]]:
        """The release's latest HISTORY_MAX revisions from `helm history`, oldest first:
        status, chart, description; no values and no manifest."""
        result = self.helm(
            "history", self.release, "--max", str(HISTORY_MAX), "-o", "json"
        )
        if result.returncode != 0:
            raise WatcherSubmitError(
                f"helm history {self.release}: exit {result.returncode}"
            )
        try:
            rows = json.loads(result.stdout)
        except ValueError as exc:
            raise WatcherSubmitError(
                f"helm history {self.release}: not JSON: {exc}"
            ) from exc
        if (
            not isinstance(rows, list)
            or not rows
            or not all(isinstance(r, dict) for r in rows)
        ):
            raise WatcherSubmitError(f"helm history {self.release}: no revision")
        return rows

    def read_backs(self, crd_has_field: bool = True) -> dict[str, bool]:
        """Each READ_BACKS entry: True where the switch still shows on."""
        cr = self.get_json("platformagent", self.name) or {}
        profile = self.get_json("agentprofile", PROFILE_NAME, missing_ok=True)
        configmaps = self.get_json("configmap") or {}
        gateway = self.get_json("deployment", self.name + GATEWAY_SUFFIX) or {}
        return {
            "cr-field": crd_has_field and cr_field_on(cr),
            "profile": profile is not None,
            "identity": identity_in_map(configmaps, self.name),
            "gateway": gateway_on(gateway),
        }

    def workloads(self) -> dict[str, Any]:
        """Every Deployment's and StatefulSet's generation, and its pods' UIDs and
        restart counts, in the install's namespace and the profiles namespace
        (keys there are prefixed PROFILES_KEY).

        Read as names and numbers only, through jsonpath, so no pod spec reaches
        this process."""
        state = _workloads(self.kubectl, "")
        if self.profiles_kubectl is not None:
            state.update(_workloads(self.profiles_kubectl, PROFILES_KEY))
        return state

    def rolling(self, key: str) -> bool:
        """What the switch rolls (ROLLING_WORKLOADS), and the triage profile's own
        warm pools, which the chart's profile brings and takes away."""
        return any(
            key == f"{kind}/{self.name}{suffix}" for kind, suffix in ROLLING_WORKLOADS
        ) or key.startswith(f"{PROFILES_KEY}deployment/{TRIAGE_POOL_PREFIX}")

    def rolled(self, before: dict[str, Any], after: dict[str, Any]) -> list[str]:
        """The allowed workloads that did change: logged, by name only, so a live
        run records the set the switch actually rolls."""
        return sorted(
            k for k in set(before) | set(after) if self.rolling(k) and before.get(k) != after.get(k)
        )

    def blast_radius(self, before: dict[str, Any], after: dict[str, Any]) -> list[str]:
        """The workloads outside ROLLING_WORKLOADS and the triage pools that changed between the two reads."""
        return sorted(
            k
            for k in set(before) | set(after)
            if not self.rolling(k) and before.get(k) != after.get(k)
        )


def _workloads(kubectl: Runner, key_prefix: str) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for kind in ("deployment", "statefulset"):
        result = kubectl(
            "get",
            kind,
            "-o",
            r'jsonpath={range .items[*]}{.metadata.name}{" "}{.metadata.generation}{"\n"}{end}',
        )
        if result.returncode != 0:
            raise WatcherSubmitError(f"kubectl get {kind}: {(result.stderr or '').strip() or 'failed'}")
        for line in result.stdout.splitlines():
            if line.strip():
                workload, generation = line.split()
                state[f"{key_prefix}{kind}/{workload}"] = {"generation": generation, "pods": {}}
    pods = kubectl(
        "get", "pod", "-o",
        r'jsonpath={range .items[*]}{.metadata.name}{" "}{.metadata.uid}{" "}{.metadata.ownerReferences[0].kind}{" "}'
        r'{.metadata.ownerReferences[0].name}{" "}{range .status.containerStatuses[*]}{.restartCount}{","}{end}{"\n"}{end}',
    )  # fmt: skip
    if pods.returncode != 0:
        raise WatcherSubmitError(f"kubectl get pod: {(pods.stderr or '').strip() or 'failed'}")
    for line in pods.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        pod, uid, owner_kind, owner = fields[:4]
        restarts = fields[4] if len(fields) > 4 else ""
        if owner_kind == "ReplicaSet":
            key = f"{key_prefix}deployment/" + owner.rsplit("-", 1)[0]
        elif owner_kind == "StatefulSet":
            key = f"{key_prefix}statefulset/" + owner
        else:
            continue
        if key in state:
            state[key]["pods"][pod] = f"{uid} {restarts}"
    return state


def check_release(install: Install, chart_digest: str, allow_failed: bool) -> None:
    """The latest revision deployed (or failed, for a restore), from this chart.

    The digest is read from the newest revision that carries one: helm rewrites
    a failed upgrade's description with its error, so a failed revision is
    vouched for by the one before it."""
    if not chart_digest:
        raise WatcherSubmitError("this checkout's chart digest is unavailable (hack/ci-env.sh chart_digest); nothing upgraded")
    rows = install.revisions()
    status = str(rows[-1].get("status") or "")
    if status != DEPLOYED and not (allow_failed and status == FAILED):
        raise WatcherSubmitError(
            f"release {install.release} is {status or 'of unknown status'}; nothing upgraded over it"
        )
    stamped = [
        str(r.get("description") or "")
        for r in rows
        if str(r.get("description") or "").startswith(DESCRIPTION_PREFIX)
    ]
    if not stamped or stamped[-1] != DESCRIPTION_PREFIX + chart_digest:
        raise WatcherSubmitError(
            f"release {install.release} was not installed from this chart (its description does not carry "
            f"{DESCRIPTION_PREFIX}{chart_digest}); nothing upgraded"
        )


def _settle(
    install: Install,
    want_on: bool,
    before: dict[str, Any],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Wait for the operator to render the gateway for the switch, then for every
    rolling workload the install has to take its new template and finish its
    rollout. Nothing runs on the install, a case or the next lease, mid-roll:
    a bus still rolling is the likeliest way for a flaky failure to leak."""
    gateway = install.name + GATEWAY_SUFFIX
    deadline = clock() + SETTLE_SECONDS
    while True:
        try:
            if gateway_on(install.get_json("deployment", gateway) or {}) == want_on:
                break
        except WatcherSubmitError:
            pass
        if clock() >= deadline:
            raise WatcherSubmitError(
                f"deployment/{gateway} was not rendered with the switch {'on' if want_on else 'off'} after {SETTLE_SECONDS}s"
            )
        sleep(POLL_SECONDS)
    # The rolling workloads this install runs (an install without the A2A
    # fabric has only the gateway), each waited on until the operator has
    # written its new template, so a rollout status read before that write
    # cannot pass on the old one.
    targets = sorted(k for k in before if install.rolling(k) and not k.startswith(PROFILES_KEY))
    unmoved = list(targets)
    last_error: WatcherSubmitError | None = None
    while True:
        try:
            now = install.workloads()
        except WatcherSubmitError as exc:
            last_error = exc
        else:
            last_error = None
            unmoved = [k for k in targets if now.get(k, {}).get("generation") == before[k]["generation"]]
            if not unmoved:
                break
        if clock() >= deadline:
            if last_error is not None:
                raise WatcherSubmitError(
                    f"could not read workloads within {SETTLE_SECONDS}s of the switch "
                    f"turning {'on' if want_on else 'off'}: {last_error}"
                ) from last_error
            raise WatcherSubmitError(
                f"{', '.join(unmoved)} did not take a new template within {SETTLE_SECONDS}s of the switch "
                f"turning {'on' if want_on else 'off'}"
            )
        sleep(POLL_SECONDS)
    for target in targets:
        result = install.kubectl("rollout", "status", target, f"--timeout={ROLLOUT_TIMEOUT}")
        if result.returncode != 0:
            raise WatcherSubmitError(f"{target} did not finish its rollout within {ROLLOUT_TIMEOUT}")


def _upgrade(
    install: Install,
    chart: Path,
    chart_digest: str,
    on: bool,
    log: Callable[[str], None],
) -> None:
    rc = install.upgrade(install.release, chart, on, DESCRIPTION_PREFIX + chart_digest)
    if rc != 0:
        try:
            status = str(install.revisions()[-1].get("status") or "unknown")
        except WatcherSubmitError:
            status = "unreadable"
        raise WatcherSubmitError(
            f"helm upgrade {install.release} ({VALUE}={'true' if on else 'false'}) exited {rc}; release status {status}"
        )
    log(
        f"Watcher submit: release {install.release} upgraded with {VALUE}={'true' if on else 'false'}"
    )


def apply(
    install: Install,
    chart: Path,
    chart_digest: str,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    log: Callable[[str], None] = print,
) -> int:
    """Turn the switch on and wait until it is in effect; EXIT_UNSUPPORTED when the install cannot express it."""
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    if not crd_declares_field(install.get_json("crd", CRD_NAME) or {}):
        log(
            f"Watcher submit: {CRD_NAME} declares no {'.'.join(CR_FIELD)}; nothing upgraded and the case runs on the install as it is"
        )
        return EXIT_UNSUPPORTED
    if not chart_reads_value(chart):
        log(
            f"Watcher submit: {chart} reads no {VALUE}; nothing upgraded and the case runs on the install as it is"
        )
        return EXIT_UNSUPPORTED
    check_release(install, chart_digest, allow_failed=False)
    before = install.workloads()
    _upgrade(install, chart, chart_digest, True, log)
    _settle(install, True, before, sleep, clock)
    if not cr_field_on(install.get_json("platformagent", install.name) or {}):
        raise WatcherSubmitError(
            f"platformagent/{install.name} does not carry {'.'.join(CR_FIELD)}: true after the upgrade"
        )
    after = install.workloads()
    log(f"Watcher submit: workloads rolled by the switch: {', '.join(install.rolled(before, after)) or 'none'}")
    changed = install.blast_radius(before, after)
    if changed:
        raise WatcherSubmitError(
            f"the switch changed workloads it must not touch: {', '.join(changed)}"
        )
    log(f"Watcher submit: on for platformagent/{install.name}")
    return 0


def restore(
    install: Install,
    chart: Path,
    chart_digest: str,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    log: Callable[[str], None] = print,
) -> int:
    """Turn the switch off when any read-back shows it on, then read every one back."""
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    crd_has_field = crd_declares_field(install.get_json("crd", CRD_NAME) or {})
    on = [k for k, v in install.read_backs(crd_has_field).items() if v]
    if not on:
        return 0
    log(f"Watcher submit: the switch shows on ({', '.join(on)}); turning it off")
    check_release(install, chart_digest, allow_failed=True)
    before = install.workloads()
    _upgrade(install, chart, chart_digest, False, log)
    _settle(install, False, before, sleep, clock)
    still = [k for k, v in install.read_backs(crd_has_field).items() if v]
    if still:
        raise WatcherSubmitError(
            f"the switch still shows on after the restore: {', '.join(still)}"
        )
    after = install.workloads()
    log(f"Watcher submit: workloads rolled by the restore: {', '.join(install.rolled(before, after)) or 'none'}")
    changed = install.blast_radius(before, after)
    if changed:
        raise WatcherSubmitError(
            f"the restore changed workloads it must not touch: {', '.join(changed)}"
        )
    log(f"Watcher submit: off for platformagent/{install.name}, every read-back clear")
    return 0


def main(argv: list[str] | None = None, install: Install | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kube_agents_bench.watcher_submit")
    sub = parser.add_subparsers(dest="command", required=True)
    cases = sub.add_parser("cases")
    cases.add_argument("tasks", nargs="*")
    for command in ("apply", "restore"):
        p = sub.add_parser(command)
        for flag in (
            "--context",
            "--namespace",
            "--name",
            "--release",
            "--chart-digest",
        ):
            p.add_argument(flag, required=True)
        p.add_argument("--chart", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "cases":
            for task in args.tasks:
                if declares(Path(task)):
                    print(Path(task).parent.name)
            return 0
        if install is None:
            install = Install(
                runner(
                    ["kubectl", "--context", args.context, "-n", args.namespace],
                    ROLLOUT_PROCESS_TIMEOUT_SECONDS,
                    request_timeout=True,
                ),
                runner(
                    [
                        "helm",
                        "--kube-context",
                        args.context,
                        "--namespace",
                        args.namespace,
                    ],
                    PROCESS_TIMEOUT_SECONDS,
                ),
                helm_upgrade_runner(args.context, args.namespace),
                args.name,
                args.release,
                runner(
                    [
                        "kubectl",
                        "--context",
                        args.context,
                        "-n",
                        args.namespace + PROFILES_NAMESPACE_SUFFIX,
                    ],
                    PROCESS_TIMEOUT_SECONDS,
                    request_timeout=True,
                ),
            )
        step = apply if args.command == "apply" else restore
        return step(install, args.chart, args.chart_digest)
    except WatcherSubmitError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
