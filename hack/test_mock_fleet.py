#!/usr/bin/env python3
"""Unit tests for hack/mock_fleet.py."""

from __future__ import annotations

import http.server
import io
import json
import re
import socket
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mock_fleet  # noqa: E402

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)


def _fleet_config_keys() -> set[str]:
    """The JSON keys of FleetConfig, which the real admin API decodes strictly."""
    config_go = (mock_fleet.REPO_ROOT / "mocks" / "fleet" / "config.go").read_text(encoding="utf-8")
    return set(re.findall(r'`json:"([^",]+)', config_go))


class _FakeAdminHandler(http.server.BaseHTTPRequestHandler):
    """Refuses what the real admin API refuses: an unknown config key, and an
    inject body without a positive per_cluster."""

    state: dict = {}
    config_keys = _fleet_config_keys()

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/admin/config":
            self._send(200, self.state.get("config", {"clusters": 1}))
            return
        if self.path == "/admin/stats" and "stats_body" in self.state:
            self._send(200, self.state["stats_body"])
            return
        if self.path == "/admin/stats":
            self._send(200, {"unmocked_refusals": self.state.get("unmocked_refusals", 0)})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if "refuse_with" in self.state:
            raw = self.state["refuse_with"].encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if self.path == "/admin/config":
            unknown = sorted(set(body) - self.config_keys)
            if unknown:
                self._send(400, {"error": f'json: unknown field "{unknown[0]}"'})
                return
            self.state["config"] = body
            self.state["applies"] = self.state.get("applies", 0) + 1
            self._send(200, body)
            return
        if self.path == "/admin/expire":
            self.state["expired"] = True
            self._send(200, {"expired_clusters": 1})
            return
        if self.path == "/admin/inject-events":
            per_cluster = body.get("per_cluster")
            if not isinstance(per_cluster, int) or per_cluster < 1:
                self._send(400, {"error": "per_cluster must be a positive integer"})
                return
            self.state["injected"] = body
            self._send(200, {"events_injected": body.get("per_cluster", 1)})
            return
        self._send(404, {"error": "not found"})


class MockFleetRunnerTest(unittest.TestCase):
    def test_shipped_profiles_load_and_match_fleet_config_schema(self) -> None:
        known_json_fields = _fleet_config_keys()
        self.assertIn("pubsub_node_lease_ratio", known_json_fields)

        for name, expected_clusters in [
            ("small", 10),
            ("l3-enterprise", 60),
            ("medium-250", 250),
            ("large-2500", 2500),
        ]:
            prof = mock_fleet.load_profile(name)
            self.assertEqual(prof.name, name)
            self.assertEqual(prof.fleet["clusters"], expected_clusters)
            runtime_cfg = mock_fleet.build_runtime_config(prof, chaos=True)
            unknown = set(runtime_cfg.keys()) - known_json_fields
            self.assertEqual(unknown, set(), f"profile {name} has keys unknown to FleetConfig")

    def test_l3_enterprise_profile_is_the_sixty_cluster_fleet_of_the_sizing_page(self) -> None:
        # docs/site/src/content/docs/deploy/fleet-sizing.md, "A fleet of 60
        # clusters": 3,000 nodes, 3,900 controllers and 30,000 pods.
        prof = mock_fleet.load_profile("l3-enterprise")
        fleet = prof.fleet
        clusters = fleet["clusters"]
        controllers = sum(
            fleet[key]
            for key in (
                "deployments_per_cluster",
                "stateful_sets_per_cluster",
                "daemon_sets_per_cluster",
                "cron_jobs_per_cluster",
            )
        )
        self.assertEqual(clusters * fleet["nodes_per_cluster"], 3000)
        self.assertEqual(clusters * controllers, 3900)
        self.assertEqual(clusters * fleet["pods_per_cluster"], 30000)
        self.assertEqual(fleet["node_pools_per_cluster"], 28)
        pull_requests = fleet["github_open_prs_per_repo"] + fleet["github_closed_prs_per_repo"]
        self.assertEqual(fleet["github_repos"] * pull_requests, 800)
        # Its limits are those of medium-250 until a run calibrates them.
        self.assertEqual(prof.thresholds, mock_fleet.load_profile("medium-250").thresholds)

    def test_chaos_overlay_sets_throttle_and_pubsub_bytes(self) -> None:
        prof = mock_fleet.load_profile("small")
        normal = mock_fleet.build_runtime_config(prof, chaos=False)
        chaotic = mock_fleet.build_runtime_config(prof, chaos=True)
        self.assertEqual(normal["throttle_every_n"], 0)
        self.assertEqual(chaotic["throttle_every_n"], mock_fleet.CHAOS_THROTTLE_EVERY_N)
        self.assertGreaterEqual(chaotic["pubsub_batch_bytes"], mock_fleet.CHAOS_PUBSUB_BATCH_BYTES)

    def test_two_tier_verdict_enforces_tier1_warns_tier2_and_flags_unmeasured(self) -> None:
        prof = mock_fleet.load_profile("small")
        ok = mock_fleet.evaluate_verdict(
            prof,
            {
                "restarts": 0,
                "unmocked_egress": 0,
                "watcher_rss_mib": 120.0,
                "kube_proxy_rss_mib": 90.0,
                "watcher_sync_seconds": 4.0,
                "paged_pod_walk_seconds": 1.2,
            },
        )
        self.assertEqual(ok["overall"], "PASS")
        self.assertEqual(ok["tier2_latency"]["status"], "PASS")

        partial = mock_fleet.evaluate_verdict(prof, {"unmocked_egress": 0})
        self.assertEqual(partial["overall"], "UNMEASURED")
        self.assertIn("restarts", partial["tier1_stability"]["unmeasured"])
        self.assertEqual(partial["tier2_latency"]["status"], "UNMEASURED")

        slow = mock_fleet.evaluate_verdict(
            prof,
            {
                "restarts": 0,
                "unmocked_egress": 0,
                "watcher_rss_mib": 120.0,
                "kube_proxy_rss_mib": 90.0,
                "watcher_sync_seconds": 30.0,
                "paged_pod_walk_seconds": 1.0,
            },
        )
        self.assertEqual(slow["overall"], "PASS")
        self.assertEqual(slow["tier2_latency"]["status"], "WARN")

        broken = mock_fleet.evaluate_verdict(
            prof,
            {
                "restarts": 1,
                "unmocked_egress": 2,
                "watcher_rss_mib": 512.0,
                "kube_proxy_rss_mib": 90.0,
            },
        )
        self.assertEqual(broken["overall"], "FAIL")
        self.assertEqual(len(broken["tier1_stability"]["failures"]), 3)

        null_metrics = mock_fleet.evaluate_verdict(
            prof,
            {
                "restarts": None,
                "unmocked_egress": None,
                "watcher_rss_mib": None,
                "kube_proxy_rss_mib": None,
                "watcher_sync_seconds": None,
                "paged_pod_walk_seconds": None,
            },
        )
        self.assertEqual(null_metrics["overall"], "UNMEASURED")
        self.assertEqual(null_metrics["tier2_latency"]["status"], "UNMEASURED")

        nan_metrics = mock_fleet.evaluate_verdict(
            prof,
            {
                "restarts": 0,
                "unmocked_egress": 0,
                "watcher_rss_mib": float("nan"),
                "kube_proxy_rss_mib": 90.0,
                "watcher_sync_seconds": "NaN",
                "paged_pod_walk_seconds": 1.0,
            },
        )
        self.assertEqual(nan_metrics["overall"], "FAIL")
        self.assertEqual(nan_metrics["tier2_latency"]["status"], "WARN")

    def test_apply_profile_and_trigger_runtime_chaos(self) -> None:
        _FakeAdminHandler.state = {"config": {"clusters": 1}, "unmocked_refusals": 0}
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAdminHandler)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            prof = mock_fleet.load_profile("small")
            res = mock_fleet.apply_profile_to_admin(url, prof, chaos=True)
            self.assertEqual(res["applied_config"]["clusters"], 10)
            self.assertEqual(res["applied_config"]["throttle_every_n"], mock_fleet.CHAOS_THROTTLE_EVERY_N)

            chaos_res = mock_fleet.trigger_runtime_chaos(url, per_cluster=5)
            self.assertTrue(_FakeAdminHandler.state.get("expired"))
            self.assertEqual(_FakeAdminHandler.state["injected"]["per_cluster"], 5)
            self.assertEqual(chaos_res["injected"]["events_injected"], 5)

            # Switching back to a non-chaos profile must not carry over retry_after_seconds or custom faults.
            _FakeAdminHandler.state["config"]["describe_delay_ms"] = 250
            clean_res = mock_fleet.apply_profile_to_admin(url, prof, chaos=False)
            self.assertEqual(clean_res["applied_config"]["throttle_every_n"], 0)
            self.assertNotIn("retry_after_seconds", clean_res["applied_config"])
            self.assertNotIn("describe_delay_ms", clean_res["applied_config"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_main_does_not_seed_unmocked_egress_from_pre_run_stats(self) -> None:
        _FakeAdminHandler.state = {"config": {"clusters": 1}, "unmocked_refusals": 7}
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAdminHandler)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mock_fleet.main(["--profile", "small", "--admin-url", url, "--allow-unmeasured"])
            verdict = json.loads(buf.getvalue())
            self.assertEqual(rc, mock_fleet.EXIT_VERDICT_PASS)
            self.assertEqual(verdict["overall"], mock_fleet.VERDICT_UNMEASURED)
            self.assertIn("unmocked_egress", verdict["tier1_stability"]["unmeasured"])
            self.assertEqual(verdict["tier1_stability"]["failures"], [])
        finally:
            srv.shutdown()
            srv.server_close()


HUGE_INT = 10**400
DEEP_NESTING = 200_000

GOOD_MEASUREMENTS = {
    "restarts": 0,
    "unmocked_egress": 0,
    "watcher_rss_mib": 120.0,
    "kube_proxy_rss_mib": 90.0,
    "watcher_sync_seconds": 4.0,
    "paged_pod_walk_seconds": 1.2,
}
MINIMAL_PROFILE = {"name": "t", "fleet": {"clusters": 1}}


class ProfileValidationTest(unittest.TestCase):
    def _load(self, profile: dict) -> mock_fleet.ScaleProfile:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.yaml"
            path.write_text(json.dumps(profile), encoding="utf-8")
            return mock_fleet.load_profile(str(path))

    def test_a_key_the_runner_does_not_read_is_refused(self) -> None:
        cases = {
            "a misspelled limit": {"thresholds": {"tier1_stability": {"max_restart": 0}}},
            "a limit in the wrong tier": {"thresholds": {"tier2_latency": {"max_restarts": 0}}},
            "an unknown tier": {"thresholds": {"tier3": {}}},
            "an unknown chaos key": {"chaos": {"throttle_every": 5}},
            "an unknown top-level key": {"threshold": {}},
        }
        for name, extra in cases.items():
            with self.subTest(name), self.assertRaises(ValueError) as ctx:
                self._load({**MINIMAL_PROFILE, **extra})
            self.assertIn("unknown key", str(ctx.exception))

    def test_a_block_or_limit_of_the_wrong_type_is_refused(self) -> None:
        cases = {
            "thresholds is a list": {"thresholds": []},
            "a tier is a number": {"thresholds": {"tier1_stability": 3}},
            "fleet is a list": {"fleet": [1]},
            "a negative limit": {"thresholds": {"tier1_stability": {"max_restarts": -1}}},
            "a text limit": {"thresholds": {"tier1_stability": {"max_restarts": "0"}}},
            "a boolean limit": {"thresholds": {"tier2_latency": {"max_watcher_sync_seconds": True}}},
            "a null limit": {"thresholds": {"tier1_stability": {"max_restarts": None}}},
            "a negative throttle": {"chaos": {"throttle_every_n": -2}},
            "a throttle with a fraction": {"chaos": {"throttle_every_n": 0.9}},
            "a throttle under fleet": {"fleet": {"clusters": 1, "throttle_every_n": 7}},
            "a null batch size": {"fleet": {"clusters": 1, "pubsub_batch_bytes": None}},
            "a null retry time": {"fleet": {"clusters": 1, "retry_after_seconds": None}},
            "a retry time with a fraction": {"fleet": {"clusters": 1, "retry_after_seconds": 1.5}},
            "a limit with a line break": {"thresholds": {"tier1_stability": {"max_restarts": "a\nb"}}},
            "a limit too large for a float": {"thresholds": {"tier1_stability": {"max_restarts": HUGE_INT}}},
        }
        for name, extra in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self._load({**MINIMAL_PROFILE, **extra})

    def test_a_limit_the_profile_does_not_set_is_not_checked(self) -> None:
        prof = self._load({**MINIMAL_PROFILE, "thresholds": {"tier1_stability": {"max_restarts": 0}}})
        verdict = mock_fleet.evaluate_verdict(prof, {"restarts": 0})
        self.assertEqual(verdict["overall"], mock_fleet.VERDICT_PASS)
        self.assertEqual(verdict["tier1_stability"]["unmeasured"], [])
        self.assertEqual(verdict["tier2_latency"]["status"], mock_fleet.VERDICT_PASS)
        # A value over a limit that is not set breaks nothing.
        verdict = mock_fleet.evaluate_verdict(prof, {"restarts": 0, "unmocked_egress": 9})
        self.assertEqual(verdict["overall"], mock_fleet.VERDICT_PASS)

    def test_a_value_that_is_not_a_measurement_breaks_its_limit(self) -> None:
        prof = mock_fleet.load_profile("small")
        tier1_cases = {
            "a negative count": ("restarts", -1),
            "a count with a fraction": ("restarts", 0.5),
            "text": ("unmocked_egress", "0"),
            "a boolean": ("restarts", False),
            "infinity": ("watcher_rss_mib", float("inf")),
            "a list": ("kube_proxy_rss_mib", [1]),
            "a list with a NaN": ("kube_proxy_rss_mib", [float("nan")]),
            "an integer too large for a float": ("watcher_rss_mib", HUGE_INT),
        }
        for name, (metric, value) in tier1_cases.items():
            with self.subTest(name):
                verdict = mock_fleet.evaluate_verdict(prof, {**GOOD_MEASUREMENTS, metric: value})
                self.assertEqual(verdict["overall"], mock_fleet.VERDICT_FAIL)
                self.assertEqual(len(verdict["tier1_stability"]["failures"]), 1)
                self.assertIn(metric, verdict["tier1_stability"]["failures"][0])
                # The verdict is JSON also when the value has no JSON form.
                json.dumps(verdict, allow_nan=False)
        verdict = mock_fleet.evaluate_verdict(prof, {**GOOD_MEASUREMENTS, "watcher_sync_seconds": -4})
        self.assertEqual(verdict["overall"], mock_fleet.VERDICT_PASS)
        self.assertEqual(verdict["tier2_latency"]["status"], mock_fleet.VERDICT_WARN)

    def test_a_value_at_the_limit_passes(self) -> None:
        prof = mock_fleet.load_profile("small")
        tier1 = prof.thresholds["tier1_stability"]
        at_limit = {
            **GOOD_MEASUREMENTS,
            "watcher_rss_mib": tier1["max_watcher_rss_mib"],
            "kube_proxy_rss_mib": tier1["max_kube_proxy_rss_mib"],
        }
        self.assertEqual(mock_fleet.evaluate_verdict(prof, at_limit)["overall"], mock_fleet.VERDICT_PASS)


class MainExitCodeTest(unittest.TestCase):
    def setUp(self) -> None:
        _FakeAdminHandler.state = {"config": {"clusters": 1}}
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAdminHandler)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def _main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mock_fleet.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def _write(self, name: str, text: str) -> str:
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_a_broken_limit_exits_1_and_writes_the_verdict(self) -> None:
        measurements = self._write("m.json", json.dumps({**GOOD_MEASUREMENTS, "restarts": 2}))
        verdict_path = str(Path(self.tmp.name) / "verdict.json")
        code, out, _ = self._main(
            "--profile", "small", "--admin-url", self.url,
            "--measurements", measurements, "--verdict-out", verdict_path,
        )
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_FAIL)
        written = json.loads(Path(verdict_path).read_text(encoding="utf-8"))
        self.assertEqual(written, json.loads(out))
        self.assertEqual(written["overall"], mock_fleet.VERDICT_FAIL)

    def test_full_measurements_inside_the_limits_exit_0(self) -> None:
        measurements = self._write("m.json", json.dumps(GOOD_MEASUREMENTS))
        code, out, _ = self._main("--profile", "small", "--admin-url", self.url, "--measurements", measurements)
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_PASS)
        self.assertEqual(json.loads(out)["overall"], mock_fleet.VERDICT_PASS)

    def test_a_missing_measurement_exits_1_unless_it_is_allowed(self) -> None:
        partial = dict(GOOD_MEASUREMENTS)
        del partial["restarts"]
        cases = {"no file": [], "a file without restarts": ["--measurements", self._write("m.json", json.dumps(partial))]}
        for name, extra in cases.items():
            with self.subTest(name):
                code, out, _ = self._main("--profile", "small", "--admin-url", self.url, *extra)
                self.assertEqual(json.loads(out)["overall"], mock_fleet.VERDICT_UNMEASURED)
                self.assertEqual(code, mock_fleet.EXIT_VERDICT_FAIL)
                code, out, _ = self._main("--profile", "small", "--admin-url", self.url, "--allow-unmeasured", *extra)
                self.assertEqual(json.loads(out)["overall"], mock_fleet.VERDICT_UNMEASURED)
                self.assertEqual(code, mock_fleet.EXIT_VERDICT_PASS)

    def test_allow_unmeasured_does_not_pass_a_broken_limit(self) -> None:
        measurements = self._write("m.json", json.dumps({"restarts": 3}))
        code, out, _ = self._main(
            "--profile", "small", "--admin-url", self.url, "--allow-unmeasured", "--measurements", measurements
        )
        self.assertEqual(json.loads(out)["overall"], mock_fleet.VERDICT_FAIL)
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_FAIL)

    def test_grade_only_changes_nothing_and_reads_the_count_of_the_mock(self) -> None:
        without_egress = dict(GOOD_MEASUREMENTS)
        del without_egress["unmocked_egress"]
        measurements = self._write("m.json", json.dumps(without_egress))
        argv = ("--profile", "small", "--admin-url", self.url, "--grade-only", "--measurements", measurements)

        _FakeAdminHandler.state["unmocked_refusals"] = 0
        code, out, _ = self._main(*argv)
        verdict = json.loads(out)
        self.assertEqual((code, verdict["overall"]), (mock_fleet.EXIT_VERDICT_PASS, mock_fleet.VERDICT_PASS))
        self.assertEqual(verdict["measurements"]["unmocked_egress"], 0)
        self.assertNotIn("apply_seconds", verdict["measurements"])

        _FakeAdminHandler.state["unmocked_refusals"] = 4
        code, out, _ = self._main(*argv)
        verdict = json.loads(out)
        self.assertEqual((code, verdict["overall"]), (mock_fleet.EXIT_VERDICT_FAIL, mock_fleet.VERDICT_FAIL))
        self.assertIn("unmocked_egress=4", verdict["tier1_stability"]["failures"][0])

        # The count of the mock replaces a count in the file.
        stale = self._write("stale.json", json.dumps(GOOD_MEASUREMENTS))
        code, out, _ = self._main("--profile", "small", "--admin-url", self.url, "--grade-only", "--measurements", stale)
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_FAIL)
        self.assertEqual(json.loads(out)["measurements"]["unmocked_egress"], 4)

        self.assertNotIn("applies", _FakeAdminHandler.state)
        self.assertEqual(_FakeAdminHandler.state["config"], {"clusters": 1})

    def test_grade_only_refuses_a_flag_that_changes_the_mock(self) -> None:
        for flag in ("--chaos", "--trigger-chaos", "--dry-run"):
            with self.subTest(flag):
                code, out, err = self._main("--profile", "small", "--admin-url", self.url, "--grade-only", flag)
                self.assertEqual(code, mock_fleet.EXIT_USAGE)
                self.assertEqual(out, "")
                self.assertIn(flag, err)
        self.assertNotIn("applies", _FakeAdminHandler.state)
        self.assertNotIn("expired", _FakeAdminHandler.state)

    def test_a_bad_measurements_file_exits_2_before_the_apply(self) -> None:
        cases = {
            "missing": str(Path(self.tmp.name) / "absent.json"),
            "not JSON": self._write("bad.json", "{not json"),
            "not an object": self._write("list.json", "[1, 2]"),
        }
        for name, path in cases.items():
            with self.subTest(name):
                code, out, err = self._main("--profile", "small", "--admin-url", self.url, "--measurements", path)
                self.assertEqual(code, mock_fleet.EXIT_USAGE)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))
                self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertNotIn("applies", _FakeAdminHandler.state)

    def test_a_refused_config_exits_2_with_the_reason_of_the_server(self) -> None:
        profile = self._write("p.yaml", json.dumps({"fleet": {"clusters": 1, "clustres": 2}}))
        code, _, err = self._main("--profile", profile, "--admin-url", self.url)
        self.assertEqual(code, mock_fleet.EXIT_USAGE)
        self.assertIn("HTTP 400", err)
        self.assertIn("unknown field", err)
        self.assertIn("clustres", err)

    def test_an_admin_endpoint_that_does_not_answer_exits_2(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        for argv in (["--profile", "small"], ["--trigger-chaos"]):
            with self.subTest(argv):
                code, _, err = self._main(*argv, "--admin-url", self.url)
                self.assertEqual(code, mock_fleet.EXIT_USAGE)
                self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))

    def test_a_profile_that_does_not_load_exits_2(self) -> None:
        bad = self._write("p.yaml", json.dumps({**MINIMAL_PROFILE, "thresholds": {"tier1_stability": {"max_restart": 0}}}))
        for profile in ("no-such-profile", bad):
            with self.subTest(profile):
                code, _, err = self._main("--profile", profile, "--dry-run")
                self.assertEqual(code, mock_fleet.EXIT_USAGE)
                self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))

    def test_a_profile_that_is_not_yaml_exits_2_with_one_line(self) -> None:
        bad = self._write("p.yaml", "fleet: {clusters: 1\nname: [unclosed\n")
        code, out, err = self._main("--profile", bad, "--dry-run")
        self.assertEqual(code, mock_fleet.EXIT_USAGE)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))
        self.assertIn("is not YAML", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_a_fleet_value_with_no_json_form_exits_2(self) -> None:
        # YAML reads these as a date, bytes and a float that is not finite; JSON carries none of them.
        for name, value in {"a date": "2020-01-01", "bytes": "!!binary aGk=", "a NaN": ".nan", "infinity": ".inf"}.items():
            with self.subTest(name):
                bad = self._write("p.yaml", f"fleet:\n  clusters: 1\n  extra: {value}\n")
                code, out, err = self._main("--profile", bad, "--dry-run")
                self.assertEqual((code, out), (mock_fleet.EXIT_USAGE, ""))
                self.assertIn("no JSON form", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
                code, out, err = self._main("--profile", bad, "--admin-url", self.url)
                self.assertEqual((code, out), (mock_fleet.EXIT_USAGE, ""))
        self.assertNotIn("applies", _FakeAdminHandler.state)

    def test_a_measurements_file_nested_too_deep_exits_2(self) -> None:
        deep = self._write("deep.json", '{"a": ' + "[" * DEEP_NESTING + "]" * DEEP_NESTING + "}")
        code, out, err = self._main(
            "--profile", "small", "--admin-url", self.url, "--grade-only", "--measurements", deep
        )
        self.assertEqual((code, out), (mock_fleet.EXIT_USAGE, ""))
        self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_an_error_page_with_line_breaks_is_one_line(self) -> None:
        _FakeAdminHandler.state["refuse_with"] = "<html>\n<body>\nnot here\n</body>\n</html>\n"
        code, out, err = self._main("--profile", "small", "--admin-url", self.url)
        self.assertEqual((code, out), (mock_fleet.EXIT_USAGE, ""))
        self.assertIn("not here", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_chaos_keeps_a_retry_time_the_profile_sets(self) -> None:
        with_retry = self._write("p.yaml", json.dumps({"fleet": {"clusters": 1, "retry_after_seconds": 9}}))
        without = self._write("q.yaml", json.dumps({"fleet": {"clusters": 1}}))
        _, out, _ = self._main("--profile", with_retry, "--chaos", "--dry-run")
        self.assertEqual(json.loads(out)["config"]["retry_after_seconds"], 9)
        _, out, _ = self._main("--profile", without, "--chaos", "--dry-run")
        self.assertEqual(json.loads(out)["config"]["retry_after_seconds"], mock_fleet.CHAOS_RETRY_AFTER_SECONDS)

    def test_a_nested_nan_in_the_file_fails_the_limit_and_prints_the_verdict(self) -> None:
        measurements = self._write(
            "m.json", json.dumps({**GOOD_MEASUREMENTS, "kube_proxy_rss_mib": [float("nan")], "extra": {"a": [float("inf")]}})
        )
        code, out, _ = self._main(
            "--profile", "small", "--admin-url", self.url, "--grade-only", "--measurements", measurements
        )
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_FAIL)
        verdict = json.loads(out)
        self.assertEqual(verdict["overall"], mock_fleet.VERDICT_FAIL)
        self.assertEqual(verdict["measurements"]["extra"], {"a": ["inf"]})

    def test_grade_only_refuses_stats_without_the_count(self) -> None:
        measurements = self._write("m.json", json.dumps(GOOD_MEASUREMENTS))
        # The mock LLM serves /admin/stats too, with other counters.
        for name, body in {"other counters": {"requests": 3}, "a list": [1], "a number": 0}.items():
            with self.subTest(name):
                _FakeAdminHandler.state["stats_body"] = body
                code, out, err = self._main(
                    "--profile", "small", "--admin-url", self.url, "--grade-only", "--measurements", measurements
                )
                self.assertEqual(code, mock_fleet.EXIT_USAGE)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))
                self.assertEqual(len(err.strip().splitlines()), 1)

    def test_a_peer_that_is_not_http_exits_2(self) -> None:
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def answer_garbage() -> None:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.recv(4096)
                conn.sendall(b"not http at all\r\n\r\n")

        threading.Thread(target=answer_garbage, daemon=True).start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        code, out, err = self._main("--profile", "small", "--admin-url", url, "--grade-only")
        self.assertEqual(code, mock_fleet.EXIT_USAGE)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))

    def test_a_dry_run_does_not_reach_the_admin_endpoint(self) -> None:
        code, out, _ = self._main("--profile", "small", "--dry-run", "--admin-url", self.url)
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_PASS)
        self.assertEqual(json.loads(out)["config"]["clusters"], 10)
        self.assertNotIn("applies", _FakeAdminHandler.state)

    def test_a_host_cluster_goes_into_the_config_as_the_file_describes_it(self) -> None:
        described = {"name": "host", "endpoint": "203.0.113.7", "location": "us-central1"}
        path = self._write("host.json", json.dumps(described))
        code, out, _ = self._main("--profile", "small", "--dry-run", "--host-cluster", f"host={path}")
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_PASS)
        self.assertEqual(json.loads(out)["config"]["host_clusters"], {"host": described})

    def test_an_apply_posts_the_host_cluster(self) -> None:
        path = self._write("host.json", json.dumps({"name": "host"}))
        code, _, err = self._main(
            "--profile", "small", "--admin-url", self.url, "--allow-unmeasured", "--host-cluster", f"host={path}",
        )
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_PASS, err)
        self.assertEqual(_FakeAdminHandler.state["config"]["host_clusters"], {"host": {"name": "host"}})

    def test_no_host_cluster_flag_leaves_the_key_out(self) -> None:
        code, out, _ = self._main("--profile", "small", "--dry-run")
        self.assertEqual(code, mock_fleet.EXIT_VERDICT_PASS)
        self.assertNotIn("host_clusters", json.loads(out)["config"])

    def test_a_host_cluster_flag_that_is_not_a_pair_or_not_json_exits_2(self) -> None:
        not_an_object = self._write("list.json", "[]")
        not_json = self._write("bad.json", "{")
        for value in ("host", "=x.json", "host=", f"host={not_an_object}", f"host={not_json}", "host=/no/such/file.json"):
            with self.subTest(value=value):
                code, _, err = self._main("--profile", "small", "--dry-run", "--host-cluster", value)
                self.assertEqual(code, mock_fleet.EXIT_USAGE)
                self.assertTrue(err.startswith(mock_fleet.ERROR_PREFIX))

    def test_a_host_cluster_with_a_mode_that_applies_nothing_exits_2(self) -> None:
        path = self._write("host.json", json.dumps({"name": "host"}))
        for mode in ("--grade-only", "--trigger-chaos"):
            with self.subTest(mode=mode):
                code, _, err = self._main("--profile", "small", "--admin-url", self.url, mode, "--host-cluster", f"host={path}")
                self.assertEqual(code, mock_fleet.EXIT_USAGE)
                self.assertIn("--host-cluster", err)
                self.assertNotIn("applies", _FakeAdminHandler.state)

    def test_the_chaos_trigger_refuses_a_host_cluster_before_it_reads_the_file(self) -> None:
        code, _, err = self._main(
            "--profile", "small", "--admin-url", self.url, "--trigger-chaos", "--host-cluster", "host=/no/such/file.json"
        )
        self.assertEqual(code, mock_fleet.EXIT_USAGE)
        self.assertIn("--trigger-chaos does not change the config", err)


if __name__ == "__main__":
    unittest.main()
