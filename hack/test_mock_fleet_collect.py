"""Unit tests for hack/mock_fleet_collect.py."""

from __future__ import annotations

import json
import ssl
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mock_fleet  # noqa: E402
import mock_fleet_collect  # noqa: E402


class _FakeProc:
    def __init__(self, pid: int = 12345, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode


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

    def test_read_proc_rss_mib_and_threads_from_proc_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            pid_dir = proc_root / "4242"
            (pid_dir / "fd").mkdir(parents=True)
            (pid_dir / "status").write_text(
                "Name:\twatcher\nVmHWM:\t  102400 kB\nVmRSS:\t   51200 kB\nThreads:\t12\n",
                encoding="utf-8",
            )
            for idx in range(5):
                (pid_dir / "fd" / str(idx)).write_text("", encoding="utf-8")

            self.assertEqual(mock_fleet_collect.read_proc_rss_mib(4242, proc_root=proc_root), (100.0, 50.0))
            self.assertEqual(mock_fleet_collect.read_proc_threads_and_fds(4242, proc_root=proc_root), (12, 5))

    def test_read_proc_rss_mib_missing_pid(self) -> None:
        self.assertEqual(mock_fleet_collect.read_proc_rss_mib(999999999), (None, None))
        self.assertIsNone(mock_fleet_collect._max_mib(None, None))
        self.assertEqual(mock_fleet_collect._max_mib(None, 42.5, 10.0), 42.5)

    def test_parse_retry_after(self) -> None:
        self.assertEqual(mock_fleet_collect._parse_retry_after(None), mock_fleet_collect.DEFAULT_RETRY_AFTER_SECONDS)
        self.assertEqual(mock_fleet_collect._parse_retry_after("not-a-number"), mock_fleet_collect.DEFAULT_RETRY_AFTER_SECONDS)
        self.assertEqual(mock_fleet_collect._parse_retry_after("nan"), mock_fleet_collect.DEFAULT_RETRY_AFTER_SECONDS)
        self.assertEqual(mock_fleet_collect._parse_retry_after("-2"), mock_fleet_collect.DEFAULT_RETRY_AFTER_SECONDS)
        self.assertEqual(mock_fleet_collect._parse_retry_after("0.25"), 0.25)
        self.assertEqual(mock_fleet_collect._parse_retry_after("999"), mock_fleet_collect.MAX_RETRY_AFTER_SECONDS)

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
        for bad_timeout in ("0", "-1", "nan", "inf", "-inf"):
            with self.subTest(sync_timeout=bad_timeout):
                self.assertEqual(
                    mock_fleet_collect.main([f"--sync-timeout={bad_timeout}"]),
                    mock_fleet.EXIT_USAGE,
                )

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
            for name in mock_fleet_collect.REQUIRED_BINARIES:
                path = bin_dir / name
                path.write_text("#!/bin/sh\n", encoding="utf-8")
                path.chmod(0o755)
            resolved = mock_fleet_collect._binary_paths(bin_dir, skip_build=True)
            self.assertEqual(set(resolved), set(mock_fleet_collect.REQUIRED_BINARIES))

    def test_walk_cluster_pods_retries_429_and_follows_continue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "tls.crt"
            key = Path(tmp) / "tls.key"
            mock_fleet_collect._generate_tls_cert(cert, key)
            calls: list[str] = []

            class FlakyPodHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802
                    calls.append(self.path)
                    if len(calls) == 1:
                        body = b"throttled"
                        self.send_response(429)
                        self.send_header("Retry-After", "0")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if "continue=" not in self.path:
                        payload = {"items": [{"name": "p1"}, {"name": "p2"}], "metadata": {"continue": "tok-2"}}
                    else:
                        payload = {"items": [{"name": "p3"}], "metadata": {}}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args: object) -> None:
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), FlakyPodHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            port = int(server.server_address[1])
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            client_ctx = ssl.create_default_context(cafile=str(cert))
            client_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            count = mock_fleet_collect._walk_cluster_pods(
                kp_port=port,
                ssl_ctx=client_ctx,
                project_id="proj",
                location="us-central1",
                cluster_idx=1,
                page_limit=2,
            )
            self.assertEqual(count, 3)
            self.assertEqual(len(calls), 3)

    def test_walk_cluster_pods_fails_when_429_retries_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "tls.crt"
            key = Path(tmp) / "tls.key"
            mock_fleet_collect._generate_tls_cert(cert, key)

            class AlwaysThrottleHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802
                    body = b"always throttled"
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args: object) -> None:
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), AlwaysThrottleHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            port = int(server.server_address[1])
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            client_ctx = ssl.create_default_context(cafile=str(cert))
            client_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            with self.assertRaises(RuntimeError) as err:
                mock_fleet_collect._walk_cluster_pods(
                    kp_port=port,
                    ssl_ctx=client_ctx,
                    project_id="proj",
                    location="us-central1",
                    cluster_idx=1,
                    page_limit=2,
                    max_retries=1,
                )
            self.assertIn("HTTP 429", str(err.exception))

    def test_auth_stub_and_wait_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "tls.crt"
            key = Path(tmp) / "tls.key"
            mock_fleet_collect._generate_tls_cert(cert, key)
            server, port = mock_fleet_collect._start_auth_stub(cert, key)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            base_url = f"https://127.0.0.1:{port}"
            mock_fleet_collect._wait_http(f"{base_url}/api/v1/namespaces/kubeagents-system/pods/watcher-0", cafile=cert)

            ctx = ssl.create_default_context(cafile=str(cert))
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ctx),
            )
            req = urllib.request.Request(
                f"{base_url}/apis/authentication.k8s.io/v1/tokenreviews",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=5.0) as resp:
                review = json.loads(resp.read())
            self.assertTrue(review["status"]["authenticated"])
            self.assertEqual(review["status"]["user"]["username"], mock_fleet_collect.WATCHER_SA_USER)

            with self.assertRaises(RuntimeError):
                mock_fleet_collect._wait_http(f"{base_url}/x", cafile=cert, proc=_FakeProc(returncode=1))

    def test_wait_watcher_sync_succeeds_and_rejects_early_exit(self) -> None:
        responses = [
            "k8s_event_watcher_watch_set_ready 0\n",
            (
                "k8s_event_watcher_watch_set_ready 1\n"
                'k8s_event_watcher_cluster_up{cluster="c-0001"} 1\n'
                'k8s_event_watcher_cluster_up{cluster="c-0002"} 1\n'
            ),
        ]

        class MetricsHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                text = responses.pop(0) if len(responses) > 1 else responses[0]
                body = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), MetricsHandler)
        port = int(server.server_address[1])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with mock.patch.object(mock_fleet_collect, "read_proc_rss_mib", return_value=(64.0, 50.0)):
            sync_s, rss = mock_fleet_collect._wait_watcher_sync(
                _FakeProc(),
                metrics_port=port,
                expected_clusters=2,
                timeout=5.0,
            )
        self.assertGreaterEqual(sync_s, 0.0)
        self.assertEqual(rss, 64.0)

        with self.assertRaises(RuntimeError):
            mock_fleet_collect._wait_watcher_sync(
                _FakeProc(returncode=2),
                metrics_port=port,
                expected_clusters=2,
                timeout=5.0,
            )


if __name__ == "__main__":
    unittest.main()
