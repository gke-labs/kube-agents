"""Unit tests for hack/mock_fleet_collect.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mock_fleet  # noqa: E402
import mock_fleet_collect  # noqa: E402


class MockFleetCollectTests(unittest.TestCase):
    def test_parse_watcher_sync_metrics(self) -> None:
        sample = "\n".join([
            "# TYPE k8s_event_watcher_watch_set_ready gauge",
            "k8s_event_watcher_watch_set_ready 1",
            'k8s_event_watcher_cluster_up{cluster="c-0001",location="us-central1",project="mock-fleet-project"} 1',
            'k8s_event_watcher_cluster_up{cluster="c-0002",location="us-central1",project="mock-fleet-project"} 1',
            'k8s_event_watcher_cluster_up{cluster="c-0003",location="us-central1",project="mock-fleet-project"} 0',
        ])
        ready, up = mock_fleet_collect.parse_watcher_sync_metrics(sample)
        self.assertTrue(ready)
        self.assertEqual(up, 2)

    def test_parse_watcher_sync_metrics_not_ready(self) -> None:
        sample = "\n".join([
            "k8s_event_watcher_watch_set_ready 0",
            'k8s_event_watcher_cluster_up{cluster="c-0001",location="us-central1",project="mock-fleet-project"} 1',
        ])
        ready, up = mock_fleet_collect.parse_watcher_sync_metrics(sample)
        self.assertFalse(ready)
        self.assertEqual(up, 1)

    def test_write_cluster_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profiles_dir = Path(tmp) / "profiles"
            mock_fleet_collect.write_cluster_profiles(
                profiles_dir,
                project_id="mock-fleet-project",
                location="us-central1",
                clusters=3,
            )
            dirs = sorted(p.name for p in profiles_dir.iterdir())
            self.assertEqual(
                dirs,
                [
                    "cluster-mock-fleet-project-us-central1-c-0001",
                    "cluster-mock-fleet-project-us-central1-c-0002",
                    "cluster-mock-fleet-project-us-central1-c-0003",
                ],
            )
            cfg = yaml.safe_load((profiles_dir / dirs[1] / "config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(
                cfg,
                {
                    "cluster_identity": {
                        "project": "mock-fleet-project",
                        "location": "us-central1",
                        "cluster": "c-0002",
                    }
                },
            )

    def test_read_proc_rss_mib_missing_pid(self) -> None:
        self.assertEqual(mock_fleet_collect.read_proc_rss_mib(999999999), (None, None))
        self.assertIsNone(mock_fleet_collect._max_mib(None, None))
        self.assertEqual(mock_fleet_collect._max_mib(None, 42.5, 10.0), 42.5)

    def test_format_summary_includes_tier_and_metrics(self) -> None:
        verdict = {
            "profile": "l3-enterprise",
            "overall": "PASS",
            "tier1_stability": {"status": "PASS", "failures": [], "unmeasured": []},
            "tier2_latency": {"status": "PASS", "warnings": [], "unmeasured": []},
            "measurements": {
                "restarts": 0,
                "unmocked_egress": 0,
                "watcher_rss_mib": 61.1,
                "kube_proxy_rss_mib": 70.8,
                "watcher_sync_seconds": 5.8,
                "watcher_resync_seconds": 4.9,
                "paged_pod_walk_seconds": 11.1,
                "paged_pod_walk_pods": 30000,
                "broker_threads_before_restart": 67,
                "broker_threads_after_stop": 65,
                "broker_threads_after_restart": 127,
                "broker_fds_before_restart": 127,
                "broker_fds_after_stop": 125,
                "broker_fds_after_restart": 247,
            },
        }
        summary = mock_fleet_collect.format_summary(verdict)
        self.assertIn("`l3-enterprise` — **PASS**", summary)
        self.assertIn("| Watcher peak RSS (MiB) | 61.1 |", summary)
        self.assertIn("| Paged pod walk (30000 pods) (s) | 11.1 |", summary)

    def test_main_rejects_invalid_numeric_flags(self) -> None:
        self.assertEqual(mock_fleet_collect.main(["--restart-cycles", "-1"]), mock_fleet.EXIT_USAGE)
        self.assertEqual(mock_fleet_collect.main(["--pod-page-limit", "0"]), mock_fleet.EXIT_USAGE)
        self.assertEqual(mock_fleet_collect.main(["--pod-walk-workers", "0"]), mock_fleet.EXIT_USAGE)
        self.assertEqual(mock_fleet_collect.main(["--sync-timeout", "0"]), mock_fleet.EXIT_USAGE)

    def test_main_exit_codes_follow_verdict(self) -> None:
        pass_verdict = {"overall": mock_fleet.VERDICT_PASS}
        fail_verdict = {"overall": mock_fleet.VERDICT_FAIL}
        unmeasured_verdict = {"overall": mock_fleet.VERDICT_UNMEASURED}
        with mock.patch.object(mock_fleet_collect, "collect", return_value=pass_verdict):
            self.assertEqual(mock_fleet_collect.main([]), mock_fleet.EXIT_VERDICT_PASS)
        with mock.patch.object(mock_fleet_collect, "collect", return_value=fail_verdict):
            self.assertEqual(mock_fleet_collect.main([]), mock_fleet.EXIT_VERDICT_FAIL)
        with mock.patch.object(mock_fleet_collect, "collect", return_value=unmeasured_verdict):
            self.assertEqual(mock_fleet_collect.main([]), mock_fleet.EXIT_VERDICT_FAIL)
            self.assertEqual(mock_fleet_collect.main(["--allow-unmeasured"]), mock_fleet.EXIT_VERDICT_PASS)

    def test_binary_paths_skip_build_checks_executables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                mock_fleet_collect._binary_paths(bin_dir, skip_build=True)
            for name in ("mock-fleet", "k8s-event-watcher", "kube-proxy"):
                path = bin_dir / name
                path.write_text("#!/bin/sh\n", encoding="utf-8")
                path.chmod(0o755)
            resolved = mock_fleet_collect._binary_paths(bin_dir, skip_build=True)
            self.assertEqual(set(resolved), {"mock-fleet", "k8s-event-watcher", "kube-proxy"})


if __name__ == "__main__":
    unittest.main()
