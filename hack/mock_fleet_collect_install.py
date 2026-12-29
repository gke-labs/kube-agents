#!/usr/bin/env python3
"""Collect the measurements of a mock fleet scale run from a kube-agents install.

Reads an install with kubectl and writes the JSON object that
hack/mock_fleet.py grades with --measurements:

  restarts                the container restarts of the namespace's pods that
                          have not completed, plus the exits of the watcher
                          process, which restarts inside its container;
  watcher_rss_mib         the event watcher's peak resident set (VmHWM), read
                          from /proc in the agent-api-auth container;
  kube_proxy_rss_mib      the largest kube-proxy container working set that
                          `kubectl top` reports now (the image has no shell,
                          so this is a current figure and not a peak);
  watcher_sync_seconds    from the watcher's "watching N cluster(s)" log line
                          to the "informer synced" line of the last of the N,
                          in the gateway pod's current log;
  paged_pod_walk_seconds  the slowest of --walk-count runs of
                          `kubectl get pods -A --chunk-size=100` in the shell
                          sandbox, against the fleet cluster --walk-kubeconfig
                          names.

A measurement the install cannot give is left out and named on stderr, so the
runner reports it UNMEASURED; it is never written as zero. unmocked_egress is
not collected here: `mock_fleet.py --grade-only` reads it from the mock.

Changes nothing on the install. The paged walk and the /proc read use
`kubectl exec`. docs/designs/mock-fleet-scale-twin.md has the run procedure.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

DEFAULT_NAMESPACE = "kubeagents-system"
DEFAULT_AGENT_NAME = "platform-agent"
DEFAULT_WALK_COUNT = 3
DEFAULT_KUBECTL_TIMEOUT_SECONDS = 300

GATEWAY_POD_INFIX = "-gateway-"
SHELL_POD_SUFFIX = "-shell-0"
WATCHER_CONTAINER = "agent-api-auth"
SHELL_CONTAINER = "shell"
KUBE_PROXY_CONTAINER = "kube-proxy"
WATCHER_BINARY = "/usr/local/bin/k8s-event-watcher"
POD_PHASE_RUNNING = "Running"
POD_PHASE_SUCCEEDED = "Succeeded"
POD_ITEMS = "items"
POD_STATUS = "status"
POD_PHASE = "phase"
POD_RESTART_COUNT = "restartCount"
POD_STATUS_LISTS = ("containerStatuses", "initContainerStatuses")
# argv[0] of the walk script, so the kubeconfig path is its $1.
WALK_SCRIPT_NAME = "walk"

# Prints the VmHWM line of each process whose command line starts with the
# watcher binary. The container has sh and no ps.
WATCHER_PEAK_SCRIPT = (
    'for p in /proc/[0-9]*; do case "$(tr "\\0" " " < $p/cmdline 2>/dev/null)" in '
    + WATCHER_BINARY
    + "*) grep VmHWM $p/status;; esac; done"
)
VMHWM_RE = re.compile(r"VmHWM:\s*(\d+)\s*kB")
KIB_PER_MIB = 1024

# One timed paged list. Prints "<pod count> <seconds>" on stdout.
WALK_PAGE_SIZE = 100
WALK_SCRIPT = (
    's=$(date +%s.%N); out=$(KUBECONFIG="$1" kubectl get pods -A --chunk-size='
    + str(WALK_PAGE_SIZE)
    + ' -o name) || exit 1; e=$(date +%s.%N); echo "$(printf "%s\n" "$out" | grep -c .) $s $e"'
)

TOP_MEMORY_RE = re.compile(r"^(\d+)(Ki|Mi|Gi)$")
TOP_UNIT_MIB = {"Ki": 1 / 1024, "Mi": 1.0, "Gi": 1024.0}
TOP_CONTAINER_COLUMN = 1
TOP_MEMORY_COLUMN = 3
TOP_COLUMNS = 4

LOG_TIME_FORMAT = "%Y/%m/%d %H:%M:%S"
LOG_TIME_CHARS = 19
LOG_WATCH_START_RE = re.compile(r"k8s-event-watcher: watching (\d+) cluster\(s\)")
LOG_INFORMER_SYNCED_RE = re.compile(r"k8s-event-watcher: \[([^\]]+)\] informer synced")
# After its start line the watcher starts a cluster again on three paths of
# k8s-operator/cmd/k8s-event-watcher/reload.go: a profile that a rescan finds,
# a profile that now names a different cluster, and the direct watcher when a
# profile first names its cluster. Each sync after one of these lines is not
# part of the start that the figure measures.
LOG_RESCAN_START_RE = re.compile(
    r"k8s-event-watcher: (?:profile \S+ (?:found on rescan|now names )|restarting the direct watcher as )"
)
# start-services.sh prints this each time the watcher process ends; the loop
# there starts it again, so the container does not restart.
LOG_WATCHER_EXITED = "start-services: k8s-event-watcher exited after"

METRIC_RESTARTS = "restarts"
METRIC_WATCHER_RSS = "watcher_rss_mib"
METRIC_KUBE_PROXY_RSS = "kube_proxy_rss_mib"
METRIC_WATCHER_SYNC = "watcher_sync_seconds"
METRIC_PAGED_WALK = "paged_pod_walk_seconds"

ROUND_DIGITS = 2
JSON_INDENT = 2
EXIT_USAGE = 2
ERROR_PREFIX = "mock_fleet_collect_install: "
ENCODING_UTF8 = "utf-8"

Kubectl = Callable[[list[str]], str]


class CollectError(Exception):
    """One measurement could not be read; the message says which and why."""


def kubectl_runner(kubeconfig: str | None, context: str | None, timeout: float) -> Kubectl:
    """A function that runs kubectl with the install's connection flags and returns stdout."""
    base = ["kubectl"]
    if kubeconfig:
        base += ["--kubeconfig", kubeconfig]
    if context:
        base += ["--context", context]

    def run(args: list[str]) -> str:
        try:
            done = subprocess.run(base + args, capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as err:
            raise CollectError(f"kubectl {' '.join(args[:3])}: {err}") from err
        if done.returncode != 0:
            raise CollectError(f"kubectl {' '.join(args[:3])} exited {done.returncode}: {done.stderr.strip()}")
        return done.stdout

    return run


def live_pods(kubectl: Kubectl, namespace: str) -> list[dict]:
    """The namespace's pods less the ones that ran to completion (finished Jobs)."""
    pods = json.loads(kubectl(["-n", namespace, "get", "pods", "-o", "json"]))
    return [pod for pod in pods.get(POD_ITEMS, []) if pod.get(POD_STATUS, {}).get(POD_PHASE) != POD_PHASE_SUCCEEDED]


def restarts(pods: list[dict]) -> int:
    """The restart counts of every container and init container of the pods."""
    total = 0
    for pod in pods:
        status = pod.get(POD_STATUS, {})
        for key in POD_STATUS_LISTS:
            total += sum(entry.get(POD_RESTART_COUNT, 0) for entry in status.get(key) or [])
    return total


def watcher_exits(log: str) -> int:
    """How many times the watcher process ended in the container's current log."""
    return sum(1 for line in log.splitlines() if LOG_WATCHER_EXITED in line)


def gateway_pod(pods: list[dict], agent: str) -> str:
    names = [
        pod["metadata"]["name"]
        for pod in pods
        if pod["metadata"]["name"].startswith(agent + GATEWAY_POD_INFIX) and pod.get(POD_STATUS, {}).get(POD_PHASE) == POD_PHASE_RUNNING
    ]
    if len(names) != 1:
        raise CollectError(f"expected one running {agent}{GATEWAY_POD_INFIX}* pod, found {len(names)}")
    return names[0]


def watcher_peak_mib(kubectl: Kubectl, namespace: str, pod: str) -> float:
    out = kubectl(["-n", namespace, "exec", pod, "-c", WATCHER_CONTAINER, "--", "sh", "-c", WATCHER_PEAK_SCRIPT])
    peaks = [int(kib) for kib in VMHWM_RE.findall(out)]
    if not peaks:
        raise CollectError(f"no {WATCHER_BINARY} process in {pod}/{WATCHER_CONTAINER}")
    return round(max(peaks) / KIB_PER_MIB, ROUND_DIGITS)


def kube_proxy_mib(kubectl: Kubectl, namespace: str) -> float:
    out = kubectl(["-n", namespace, "top", "pods", "--containers", "--no-headers"])
    readings = []
    for line in out.splitlines():
        cells = line.split()
        if len(cells) < TOP_COLUMNS or cells[TOP_CONTAINER_COLUMN] != KUBE_PROXY_CONTAINER:
            continue
        match = TOP_MEMORY_RE.match(cells[TOP_MEMORY_COLUMN])
        if match is None:
            raise CollectError(f"kubectl top gave a memory figure this script does not read: {cells[TOP_MEMORY_COLUMN]}")
        readings.append(int(match.group(1)) * TOP_UNIT_MIB[match.group(2)])
    if not readings:
        raise CollectError(f"kubectl top lists no {KUBE_PROXY_CONTAINER} container")
    return round(max(readings), ROUND_DIGITS)


def watcher_sync_seconds(log: str) -> float:
    """Seconds from the watcher's last "watching N cluster(s)" line to the sync of the last of the N.

    Refused until N distinct clusters have synced after that line: a figure
    taken while the watcher still syncs, or with a cluster that never syncs,
    is the time to the last cluster so far and not the time to a synced fleet.
    Refused also when a profile rescan started a cluster after that line: its
    sync would stand in for a cluster of the start, or move the figure to the
    time of the rescan.
    """
    started = None
    expected = 0
    rescanned = False
    synced: dict[str, datetime] = {}
    for line in log.splitlines():
        start = LOG_WATCH_START_RE.search(line)
        if start is not None:
            started, expected, synced, rescanned = _log_time(line), int(start.group(1)), {}, False
            continue
        if started is not None and LOG_RESCAN_START_RE.search(line) is not None:
            rescanned = True
            continue
        done = LOG_INFORMER_SYNCED_RE.search(line)
        if done is not None and started is not None:
            synced.setdefault(done.group(1), _log_time(line))
    if started is None:
        raise CollectError('the watcher log has no "watching N cluster(s)" line; it may have rotated')
    if expected == 0:
        raise CollectError("the watcher watches no cluster")
    if rescanned:
        raise CollectError(
            "a profile rescan started a cluster after the watcher started; "
            "restart the gateway when the fleet is complete"
        )
    if len(synced) > expected:
        raise CollectError(f"{len(synced)} clusters have synced and the watcher started with {expected}")
    if len(synced) < expected:
        raise CollectError(
            f"{len(synced)} of {expected} clusters have synced (the watcher logs a cluster by name, "
            "so two clusters with one name count once)"
        )
    return (max(synced.values()) - started).total_seconds()


def _log_time(line: str) -> datetime:
    try:
        return datetime.strptime(line[:LOG_TIME_CHARS], LOG_TIME_FORMAT)
    except ValueError as err:
        raise CollectError(f"a watcher log line has no timestamp: {line[:LOG_TIME_CHARS]!r}") from err


def paged_walk_seconds(kubectl: Kubectl, namespace: str, pod: str, kubeconfig: str, count: int) -> float:
    slowest = 0.0
    for _ in range(count):
        out = kubectl(["-n", namespace, "exec", pod, "-c", SHELL_CONTAINER, "--", "sh", "-c", WALK_SCRIPT, WALK_SCRIPT_NAME, kubeconfig])
        try:
            pods, start, end = out.split()
            listed, seconds = int(pods), float(end) - float(start)
        except ValueError as err:
            raise CollectError(f"the paged walk printed {out.strip()!r}") from err
        if listed == 0:
            raise CollectError(f"the paged walk with {kubeconfig} listed no pod")
        slowest = max(slowest, seconds)
    return round(slowest, ROUND_DIGITS)


def collect(kubectl: Kubectl, namespace: str, agent: str, walk_kubeconfig: str | None, walk_count: int) -> tuple[dict, list[str]]:
    """The measurements the install gives, and one line for each it does not."""
    pods = live_pods(kubectl, namespace)
    if not pods:
        raise CollectError(f"namespace {namespace} has no pod")
    measurements: dict = {}
    missing: list[str] = []

    def measure(name: str, read: Callable[[], float]) -> None:
        try:
            measurements[name] = read()
        except CollectError as err:
            missing.append(f"{name}: {err}")

    # The watcher's figures all come from the one gateway pod and its log.
    # Without them the restart count would leave out the watcher's own exits,
    # so it is not written either.
    try:
        gateway = gateway_pod(pods, agent)
        log = kubectl(["-n", namespace, "logs", gateway, "-c", WATCHER_CONTAINER])
    except CollectError as err:
        missing += [f"{name}: {err}" for name in (METRIC_RESTARTS, METRIC_WATCHER_RSS, METRIC_WATCHER_SYNC)]
    else:
        measurements[METRIC_RESTARTS] = restarts(pods) + watcher_exits(log)
        measure(METRIC_WATCHER_RSS, lambda: watcher_peak_mib(kubectl, namespace, gateway))
        measure(METRIC_WATCHER_SYNC, lambda: watcher_sync_seconds(log))
    measure(METRIC_KUBE_PROXY_RSS, lambda: kube_proxy_mib(kubectl, namespace))
    if walk_kubeconfig:
        shell = agent + SHELL_POD_SUFFIX
        measure(METRIC_PAGED_WALK, lambda: paged_walk_seconds(kubectl, namespace, shell, walk_kubeconfig, walk_count))
    else:
        missing.append(f"{METRIC_PAGED_WALK}: no --walk-kubeconfig")
    return measurements, missing


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True, help="File to write the measurements JSON object to.")
    parser.add_argument("--kubeconfig", help="Kubeconfig of the install's host cluster (kubectl's default when omitted).")
    parser.add_argument("--context", help="Kubectl context of the install's host cluster.")
    parser.add_argument("--namespace", default=DEFAULT_NAMESPACE, help="Namespace of the install (default: %(default)s).")
    parser.add_argument("--agent-name", default=DEFAULT_AGENT_NAME, help="Name of the PlatformAgent (default: %(default)s).")
    parser.add_argument(
        "--walk-kubeconfig",
        help="Path, inside the shell sandbox, of a kubeconfig for one fleet cluster; the paged pod walk is skipped without it.",
    )
    parser.add_argument("--walk-count", type=int, default=DEFAULT_WALK_COUNT, help="Paged walks to time; the slowest is kept (default: %(default)s).")
    parser.add_argument(
        "--kubectl-timeout-seconds",
        type=float,
        default=DEFAULT_KUBECTL_TIMEOUT_SECONDS,
        help="Limit for one kubectl call (default: %(default)s).",
    )
    args = parser.parse_args(argv)
    if args.walk_count < 1:
        parser.error("--walk-count must be at least 1")
    return args


def main(argv: list[str] | None = None, kubectl: Kubectl | None = None) -> int:
    args = parse_args(argv)
    run = kubectl or kubectl_runner(args.kubeconfig, args.context, args.kubectl_timeout_seconds)
    try:
        measurements, missing = collect(run, args.namespace, args.agent_name, args.walk_kubeconfig, args.walk_count)
    except (CollectError, json.JSONDecodeError) as err:
        print(f"{ERROR_PREFIX}{err}", file=sys.stderr)
        return EXIT_USAGE
    for line in missing:
        print(f"{ERROR_PREFIX}not measured: {line}", file=sys.stderr)
    try:
        Path(args.out).write_text(json.dumps(measurements, indent=JSON_INDENT) + "\n", encoding=ENCODING_UTF8)
    except OSError as err:
        print(f"{ERROR_PREFIX}cannot write {args.out}: {err}", file=sys.stderr)
        return EXIT_USAGE
    print(json.dumps(measurements, indent=JSON_INDENT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
