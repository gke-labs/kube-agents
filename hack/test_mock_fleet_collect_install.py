"""Tests for hack/mock_fleet_collect_install.py, with kubectl replaced by canned output."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mock_fleet_collect_install as collect  # noqa: E402

NAMESPACE = "kubeagents-system"
GATEWAY = "platform-agent-gateway-abc-1"


def _pod(name, phase="Running", restarts=(0,), init_restarts=()):
    return {
        "metadata": {"name": name},
        "status": {
            "phase": phase,
            "containerStatuses": [{"restartCount": n} for n in restarts],
            "initContainerStatuses": [{"restartCount": n} for n in init_restarts],
        },
    }


PODS = {
    "items": [
        _pod(GATEWAY, restarts=(1, 0), init_restarts=(2,)),
        _pod("platform-agent-shell-0"),
        _pod("platform-agent-kube-proxy-x", restarts=(3,)),
        _pod("a-finished-job", phase="Succeeded", restarts=(9,)),
        _pod("an-evicted-pod", phase="Failed", restarts=(4,)),
    ]
}
TOP = """\
platform-agent-kube-proxy-x   kube-proxy   3m   20Mi
platform-agent-kube-proxy-y   kube-proxy   2m   31Mi
platform-agent-gateway-abc-1  agent-api-auth  9m  900Mi
"""
WATCHER_LOG = """\
start-services: k8s-event-watcher /metrics listener on :9095
2026/12/21 21:30:10 k8s-event-watcher: /metrics listening on [::]:9095
2026/12/21 21:32:52 k8s-event-watcher: agent gateway at http://127.0.0.1:8642 answered; watching events
2026/12/21 21:32:52 k8s-event-watcher: watching 2 cluster(s) → daemon http://127.0.0.1:8699 (mode=per-incident, owner=platform)
2026/12/21 21:32:52 k8s-event-watcher: [c-0004] informer synced, now watching
2026/12/21 21:33:02 k8s-event-watcher: [c-0055] informer synced, now watching
"""
PEAK = "VmHWM:\t   75571 kB\n"


class FakeKubectl:
    """Answers each kubectl call by its verb, and records the calls."""

    def __init__(self, **answers):
        self.answers = {"pods": json.dumps(PODS), "top": TOP, "logs": WATCHER_LOG, "peak": PEAK, "walk": ["500 10.0 13.5"]}
        self.answers.update(answers)
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        verb = args[2]
        if verb == "exec":
            verb = "walk" if "-c" in args and args[args.index("-c") + 1] == collect.SHELL_CONTAINER else "peak"
        if verb == "get":
            verb = "pods"
        answer = self.answers[verb]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _collect(kubectl, walk="/home/hermes/.kubeconfigs/one.yaml", count=1):
    return collect.collect(kubectl, NAMESPACE, "platform-agent", walk, count)


class CollectTest(unittest.TestCase):
    def test_every_measurement_is_read(self):
        measurements, missing = _collect(FakeKubectl())
        self.assertEqual(missing, [])
        self.assertEqual(
            measurements,
            {
                "restarts": 10,
                "watcher_rss_mib": 73.8,
                "kube_proxy_rss_mib": 31.0,
                "watcher_sync_seconds": 10.0,
                "paged_pod_walk_seconds": 3.5,
            },
        )

    def test_a_completed_pod_adds_no_restart_and_a_failed_pod_does(self):
        self.assertEqual(collect.restarts(collect.live_pods(FakeKubectl(), NAMESPACE)), 10)

    def test_each_exit_of_the_watcher_process_is_a_restart(self):
        log = (
            "start-services: k8s-event-watcher exited after 400s (consecutive short exits: 0); retrying in 5s\n"
            + WATCHER_LOG
            + "start-services: k8s-event-watcher exited after 12s (consecutive short exits: 1); retrying in 5s\n"
        )
        measurements, _ = _collect(FakeKubectl(logs=log))
        self.assertEqual(measurements["restarts"], 12)

    def test_the_slowest_walk_is_kept(self):
        kubectl = FakeKubectl(walk=["500 0.0 2.0", "500 0.0 7.25", "500 0.0 1.0"])
        measurements, _ = _collect(kubectl, count=3)
        self.assertEqual(measurements["paged_pod_walk_seconds"], 7.25)

    def test_the_walk_runs_in_the_shell_with_the_named_kubeconfig(self):
        kubectl = FakeKubectl()
        _collect(kubectl, walk="/k/one.yaml")
        walk = [call for call in kubectl.calls if collect.SHELL_CONTAINER in call][0]
        self.assertEqual(walk[3], "platform-agent-shell-0")
        self.assertEqual(walk[-1], "/k/one.yaml")

    def test_a_walk_that_lists_nothing_is_not_a_measurement(self):
        measurements, missing = _collect(FakeKubectl(walk=["0 0.0 0.2"]))
        self.assertNotIn("paged_pod_walk_seconds", measurements)
        self.assertEqual(len(missing), 1)
        self.assertIn("listed no pod", missing[0])

    def test_no_walk_kubeconfig_leaves_the_walk_out_and_says_so(self):
        measurements, missing = _collect(FakeKubectl(), walk=None)
        self.assertNotIn("paged_pod_walk_seconds", measurements)
        self.assertEqual(missing, ["paged_pod_walk_seconds: no --walk-kubeconfig"])

    def test_a_failed_read_is_left_out_and_the_others_stay(self):
        kubectl = FakeKubectl(top=collect.CollectError("metrics API not available"))
        measurements, missing = _collect(kubectl)
        self.assertNotIn("kube_proxy_rss_mib", measurements)
        self.assertEqual(measurements["watcher_rss_mib"], 73.8)
        self.assertIn("metrics API not available", missing[0])

    def test_no_watcher_process_is_not_zero(self):
        measurements, missing = _collect(FakeKubectl(peak=""))
        self.assertNotIn("watcher_rss_mib", measurements)
        self.assertIn("k8s-event-watcher", missing[0])

    def test_two_gateway_pods_leave_the_watcher_figures_and_the_restarts_out(self):
        pods = {"items": PODS["items"] + [_pod("platform-agent-gateway-abc-2")]}
        measurements, missing = _collect(FakeKubectl(pods=json.dumps(pods)))
        for name in ("restarts", "watcher_rss_mib", "watcher_sync_seconds"):
            self.assertNotIn(name, measurements)
        self.assertEqual(len(missing), 3)

    def test_a_gateway_pod_that_does_not_run_is_not_the_gateway(self):
        pods = {"items": PODS["items"] + [_pod("platform-agent-gateway-abc-2", phase="Pending")]}
        measurements, missing = _collect(FakeKubectl(pods=json.dumps(pods)))
        self.assertEqual(missing, [])
        self.assertEqual(measurements["watcher_rss_mib"], 73.8)

    def test_no_running_pod_is_an_error(self):
        with self.assertRaises(collect.CollectError):
            _collect(FakeKubectl(pods=json.dumps({"items": []})))


class WatcherSyncTest(unittest.TestCase):
    def test_a_log_with_no_start_line_is_refused(self):
        with self.assertRaises(collect.CollectError):
            collect.watcher_sync_seconds("2026/12/21 21:33:02 k8s-event-watcher: [c-1] informer synced, now watching\n")

    def test_a_fleet_that_has_not_all_synced_is_refused(self):
        log = (
            "2026/12/21 21:32:52 k8s-event-watcher: watching 2500 cluster(s) → daemon http://127.0.0.1:8699\n"
            "2026/12/21 21:32:55 k8s-event-watcher: [c-0001] informer synced, now watching\n"
        )
        with self.assertRaisesRegex(collect.CollectError, "1 of 2500"):
            collect.watcher_sync_seconds(log)

    def test_a_cluster_that_syncs_twice_counts_once(self):
        log = (
            "2026/12/21 21:32:52 k8s-event-watcher: watching 2 cluster(s) → daemon http://127.0.0.1:8699\n"
            "2026/12/21 21:32:55 k8s-event-watcher: [c-0001] informer synced, now watching\n"
            "2026/12/21 21:40:00 k8s-event-watcher: [c-0001] informer synced, now watching\n"
        )
        with self.assertRaisesRegex(collect.CollectError, "1 of 2"):
            collect.watcher_sync_seconds(log)

    def test_a_cluster_that_a_rescan_started_gives_no_figure(self):
        start = "2026/12/21 21:32:52 k8s-event-watcher: watching 2 cluster(s) → daemon http://127.0.0.1:8699\n"
        late = "2026/12/21 22:33:00 k8s-event-watcher: [c-0003] informer synced, now watching\n"
        # The three lines of reload.go that come before a start after the start line.
        restarts = {
            "found on rescan": "2026/12/21 22:32:52 k8s-event-watcher: profile cluster-p-c-0003-r found on rescan; "
            "starting a watcher for p/r/c-0003\n",
            "now names": "2026/12/21 22:32:52 k8s-event-watcher: profile cluster-p-c-0002-r now names p/r/c-0003; "
            "restarting its watcher\n",
            "direct watcher": "2026/12/21 22:32:52 k8s-event-watcher: restarting the direct watcher as p/r/c-0003, "
            "so its payloads and series carry the project and location profile cluster-p-c-0003-r names\n",
        }
        first = "2026/12/21 21:32:55 k8s-event-watcher: [c-0001] informer synced, now watching\n"
        second = "2026/12/21 21:32:56 k8s-event-watcher: [c-0002] informer synced, now watching\n"
        for path, line in restarts.items():
            for name, log in (
                ("late cluster after a full start", start + first + second + line + late),
                ("late cluster in place of one that never synced", start + first + line + late),
            ):
                with self.subTest(path=path, case=name), self.assertRaisesRegex(collect.CollectError, "rescan"):
                    collect.watcher_sync_seconds(log)

    def test_more_synced_clusters_than_the_start_line_names_give_no_figure(self):
        log = (
            "2026/12/21 21:32:52 k8s-event-watcher: watching 1 cluster(s) → daemon http://127.0.0.1:8699\n"
            "2026/12/21 21:32:55 k8s-event-watcher: [c-0001] informer synced, now watching\n"
            "2026/12/21 21:32:56 k8s-event-watcher: [c-0002] informer synced, now watching\n"
        )
        with self.assertRaisesRegex(collect.CollectError, "2 clusters have synced"):
            collect.watcher_sync_seconds(log)

    def test_a_watcher_with_no_cluster_is_refused(self):
        with self.assertRaises(collect.CollectError):
            collect.watcher_sync_seconds("2026/12/21 21:32:52 k8s-event-watcher: watching 0 cluster(s) → daemon x\n")

    def test_the_last_start_is_the_one_measured(self):
        log = WATCHER_LOG + (
            "2026/12/21 22:00:00 k8s-event-watcher: watching 1 cluster(s) → daemon http://127.0.0.1:8699\n"
            "2026/12/21 22:00:04 k8s-event-watcher: [c-0001] informer synced, now watching\n"
        )
        self.assertEqual(collect.watcher_sync_seconds(log), 4.0)


class KubeProxyTest(unittest.TestCase):
    def test_units_are_read_as_mebibytes(self):
        top = "p kube-proxy 1m 2048Ki\nq kube-proxy 1m 1Gi\n"
        self.assertEqual(collect.kube_proxy_mib(FakeKubectl(top=top), NAMESPACE), 1024.0)

    def test_an_unknown_unit_is_refused(self):
        with self.assertRaises(collect.CollectError):
            collect.kube_proxy_mib(FakeKubectl(top="p kube-proxy 1m 20M\n"), NAMESPACE)


class MainTest(unittest.TestCase):
    def test_the_file_holds_the_measurements(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "measurements.json"
            code = collect.main(["--out", str(out), "--walk-kubeconfig", "/k/one.yaml", "--walk-count", "1"], kubectl=FakeKubectl())
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.read_text())["restarts"], 10)

    def test_an_unreadable_install_writes_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "measurements.json"
            code = collect.main(["--out", str(out)], kubectl=FakeKubectl(pods=collect.CollectError("no cluster")))
            self.assertEqual(code, collect.EXIT_USAGE)
            self.assertFalse(out.exists())

    def test_a_path_that_cannot_be_written_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "no-such-directory" / "measurements.json"
            code = collect.main(["--out", str(out)], kubectl=FakeKubectl())
            self.assertEqual(code, collect.EXIT_USAGE)


if __name__ == "__main__":
    unittest.main()
