"""Tests for hack/ci_sweep_compute_plants.py (#2552).

Verifies that:
1. Resource identification strictly matches the fixed description prefix
   ("kube-agents-bench plant"), or the managed-by=kube-agents-bench label where
   the kind takes one, with age gating rooted on the parent plant object
   (and standalone/orphan resources).
2. Deletion order, a kind before whatever it holds: clusters, then consumer
   forwarding rules -> service attachments -> producer forwarding rules ->
   backend services -> health checks (ChainSweepTest), then
   Addresses -> Subnets -> Networks, then alert policies labelled
   managed-by=kube-agents-bench (#3797), gated on their own creation time.
   Instances, security policies, routers and peerings slot into that order
   where what they hold allows (NetworkingPlantSweepTest).
3. Regional vs global addresses, rules, backend services and health checks are correctly scoped.
4. Dry-run runs list commands and invokes no delete commands.
5. Failures (list error, delete failure) are handled and reported without unhandled crashes.
6. Boskos pool walk, stranded resets, and report generation follow repository standards.
"""

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

from tests.testing import termination_handlers

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE_PATH = _REPO_ROOT / "hack" / "ci_sweep_compute_plants.py"

_spec = importlib.util.spec_from_file_location("ci_sweep_compute_plants", _MODULE_PATH)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"could not load {_MODULE_PATH}")
sweep = importlib.util.module_from_spec(_spec)
sys.modules["ci_sweep_compute_plants"] = sweep
_spec.loader.exec_module(sweep)


def setUpModule():
    global _TERMINATION_HANDLERS
    _TERMINATION_HANDLERS = termination_handlers.install()


def tearDownModule():
    _TERMINATION_HANDLERS.uninstall()


class MatchesPlantDescriptionTest(unittest.TestCase):
    def test_planter_main_tf_description_matches_prefix(self):
        """Proves the planter stack's plant_description matches PLANT_DESCRIPTION_PREFIX."""
        planter_tf = _REPO_ROOT / "bench" / "tf" / "prebuilt" / "subnet-range-exhaustion" / "main.tf"
        self.assertTrue(planter_tf.is_file(), f"{planter_tf} must exist")
        content = planter_tf.read_text(encoding="utf-8")
        match = re.search(r'(?m)^\s*plant_description\s*=\s*"([^"]+)"', content)
        self.assertIsNotNone(match, "plant_description must be defined in main.tf")
        assert match is not None
        plant_desc = match.group(1)
        self.assertTrue(
            sweep.matches_plant_description(plant_desc),
            f"Planter description {plant_desc!r} does not match prefix {sweep.PLANT_DESCRIPTION_PREFIX!r}",
        )

    def test_exact_prefix_matches(self):
        desc = "kube-agents-bench plant (networking-audit-subnet-range-exhaustion); safe to delete"
        self.assertTrue(sweep.matches_plant_description(desc))

    def test_short_prefix_matches(self):
        self.assertTrue(sweep.matches_plant_description("kube-agents-bench plant"))

    def test_whitespace_padded_prefix_matches(self):
        self.assertTrue(sweep.matches_plant_description("   kube-agents-bench plant custom   "))

    def test_unrelated_description_does_not_match(self):
        self.assertFalse(sweep.matches_plant_description("default VPC network"))
        self.assertFalse(sweep.matches_plant_description("GKE cluster network"))
        self.assertFalse(sweep.matches_plant_description("user-created plant"))

    def test_empty_or_none_does_not_match(self):
        self.assertFalse(sweep.matches_plant_description(""))
        self.assertFalse(sweep.matches_plant_description("   "))
        self.assertFalse(sweep.matches_plant_description(None))
        self.assertFalse(sweep.matches_plant_description(123))  # type: ignore


class ResourceNameTest(unittest.TestCase):
    def test_extract_from_gcp_url(self):
        self.assertEqual(
            sweep.resource_name("https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-1"),
            "vpc-1",
        )
        self.assertEqual(
            sweep.resource_name("projects/p/regions/us-west4/subnetworks/sub-1"),
            "sub-1",
        )

    def test_bare_name_and_empty(self):
        self.assertEqual(sweep.resource_name("net-1"), "net-1")
        self.assertEqual(sweep.resource_name(""), "")
        self.assertEqual(sweep.resource_name(None), "")


class ResourceRegionTest(unittest.TestCase):
    def test_extract_from_gcp_url(self):
        self.assertEqual(
            sweep.resource_region("https://www.googleapis.com/compute/v1/projects/p/regions/us-west4/subnetworks/sub-1"),
            "us-west4",
        )
        self.assertEqual(
            sweep.resource_region("projects/p/regions/europe-west1/subnetworks/sub-2"),
            "europe-west1",
        )

    def test_no_region_in_url_or_empty(self):
        self.assertEqual(sweep.resource_region("https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-1"), "")
        self.assertEqual(sweep.resource_region(""), "")
        self.assertEqual(sweep.resource_region(None), "")


class TimestampAgeTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 7, 12, 0, 0, tzinfo=timezone.utc)

    def test_parse_timestamp_formats(self):
        # UTC Z format
        dt1 = sweep.parse_timestamp("2026-10-07T10:00:00Z")
        self.assertIsNotNone(dt1)
        self.assertEqual(dt1.tzinfo, timezone.utc)

        # Offset format
        dt2 = sweep.parse_timestamp("2026-10-07T05:00:00-07:00")
        self.assertIsNotNone(dt2)
        self.assertEqual(dt2.astimezone(timezone.utc), datetime(2026, 10, 7, 12, 0, 0, tzinfo=timezone.utc))

        # Invalid formats
        self.assertIsNone(sweep.parse_timestamp("not-a-timestamp"))
        self.assertIsNone(sweep.parse_timestamp(""))
        self.assertIsNone(sweep.parse_timestamp(None))

    def test_is_older_than_threshold(self):
        # 5 hours ago, threshold 4 hours -> True
        five_hours_ago = (self.now - timedelta(hours=5)).isoformat()
        self.assertTrue(sweep.is_older_than(five_hours_ago, 4.0, now=self.now))

        # 1 hour ago, threshold 4 hours -> False (active run protection)
        one_hour_ago = (self.now - timedelta(hours=1)).isoformat()
        self.assertFalse(sweep.is_older_than(one_hour_ago, 4.0, now=self.now))

        # Exactly 4 hours ago -> True
        four_hours_ago = (self.now - timedelta(hours=4)).isoformat()
        self.assertTrue(sweep.is_older_than(four_hours_ago, 4.0, now=self.now))

        # Unparseable or missing timestamp -> True (treated as old so leaks are swept)
        self.assertTrue(sweep.is_older_than("invalid", 4.0, now=self.now))
        self.assertTrue(sweep.is_older_than(None, 4.0, now=self.now))
        self.assertTrue(sweep.is_older_than("", 4.0, now=self.now))


class PoolProjectsTest(unittest.TestCase):
    def test_extracts_mapped_projects(self):
        script_content = """#!/usr/bin/env bash
gitops_repo_for_project() {
  case "$1" in
    kube-agents-evals) echo "gke-agentic/kube-agents-evals-infra" ;;
    kube-agents-evals-2) echo "gke-agentic/kube-agents-evals-2-infra" ;;
  esac
}
"""
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write(script_content)
            temp_path = tf.name
        try:
            projects = sweep.pool_projects(temp_path)
            self.assertEqual(projects, {"kube-agents-evals", "kube-agents-evals-2"})
        finally:
            pathlib.Path(temp_path).unlink(missing_ok=True)

    def test_missing_function_raises_sweep_error(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
            tf.write("#!/usr/bin/env bash\necho hello\n")
            temp_path = tf.name
        try:
            with self.assertRaises(sweep.SweepError):
                sweep.pool_projects(temp_path)
        finally:
            pathlib.Path(temp_path).unlink(missing_ok=True)


class ListComputeResourcesTest(unittest.TestCase):
    def test_successful_list(self):
        fake_runner = mock.Mock()
        fake_runner.return_value = mock.Mock(
            returncode=0,
            stdout=json.dumps([{"name": "res-1"}]),
            stderr="",
        )
        items = sweep.list_compute_resources("test-proj", "addresses", runner=fake_runner)
        self.assertEqual(items, [{"name": "res-1"}])
        fake_runner.assert_called_once_with(
            ["gcloud", "compute", "addresses", "list", "--project=test-proj", "--format=json"],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_list_failure_raises_sweep_error(self):
        fake_runner = mock.Mock()
        fake_runner.return_value = mock.Mock(
            returncode=1,
            stdout="",
            stderr="permission denied",
        )
        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.list_compute_resources("test-proj", "networks", runner=fake_runner)
        self.assertIn("could not list networks in test-proj: permission denied", str(ctx.exception))

    def test_non_json_output_raises_sweep_error(self):
        fake_runner = mock.Mock()
        fake_runner.return_value = mock.Mock(
            returncode=0,
            stdout="<html>502 Bad Gateway</html>",
            stderr="",
        )
        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.list_compute_resources("test-proj", "addresses", runner=fake_runner)
        self.assertIn("is not JSON", str(ctx.exception))


class SweepProjectTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 7, 12, 0, 0, tzinfo=timezone.utc)
        self.old_ts = (self.now - timedelta(hours=6)).isoformat()
        self.recent_ts = (self.now - timedelta(hours=1)).isoformat()
        self.plant_desc = "kube-agents-bench plant (subnet-range-exhaustion); safe to delete"

    def test_dependency_order_addresses_then_subnets_then_networks(self):
        """Proves addresses are deleted first, then subnets, then networks."""
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            # Handle list calls
            if "list" in cmd:
                if "addresses" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-addr-1",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                            "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                        }]),
                        stderr="",
                    )
                if "subnets" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-subnet-1",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                            "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                        }]),
                        stderr="",
                    )
                if "networks" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-vpc-1",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                        }]),
                        stderr="",
                    )
            # Handle delete calls
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], ["bench-addr-1"])
        self.assertEqual(res["subnets"], ["bench-subnet-1"])
        self.assertEqual(res["networks"], ["bench-vpc-1"])

        # Extract only delete commands
        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(len(delete_cmds), 3)

        # 1st delete must be address
        self.assertEqual(delete_cmds[0], [
            "gcloud", "compute", "addresses", "delete", "bench-addr-1",
            "--project=my-project", "--region=us-west4", "--quiet",
        ])
        # 2nd delete must be subnet
        self.assertEqual(delete_cmds[1], [
            "gcloud", "compute", "networks", "subnets", "delete", "bench-subnet-1",
            "--project=my-project", "--region=us-west4", "--quiet",
        ])
        # 3rd delete must be network
        self.assertEqual(delete_cmds[2], [
            "gcloud", "compute", "networks", "delete", "bench-vpc-1",
            "--project=my-project", "--quiet",
        ])

    def test_subnet_delete_strips_trailing_slash_from_region_url(self):
        """Proves subnet delete extracts region name via resource_name even with a trailing slash."""
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd and "subnets" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "bench-subnet-slash",
                        "description": self.plant_desc,
                        "creationTimestamp": self.old_ts,
                        "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4/",
                    }]),
                    stderr="",
                )
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout="[]", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["subnets"], ["bench-subnet-slash"])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(len(delete_cmds), 1)
        self.assertEqual(delete_cmds[0], [
            "gcloud", "compute", "networks", "subnets", "delete", "bench-subnet-slash",
            "--project=my-project", "--region=us-west4", "--quiet",
        ])

    def test_global_address_command_shape(self):
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd and "addresses" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "bench-global-addr",
                        "description": self.plant_desc,
                        "creationTimestamp": self.old_ts,
                        # No region field
                    }]),
                    stderr="",
                )
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout="[]", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], ["bench-global-addr"])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(len(delete_cmds), 1)
        self.assertEqual(delete_cmds[0], [
            "gcloud", "compute", "addresses", "delete", "bench-global-addr",
            "--project=my-project", "--global", "--quiet",
        ])

    def test_recent_or_unmatched_resources_are_not_touched(self):
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd and "addresses" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([
                        # Recent plant (1h old) - should NOT be deleted (active eval protection)
                        {"name": "recent-addr", "description": self.plant_desc, "creationTimestamp": self.recent_ts},
                        # Old non-plant (6h old) - should NOT be deleted
                        {"name": "prod-addr", "description": "production IP", "creationTimestamp": self.old_ts},
                    ]),
                    stderr="",
                )
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout="[]", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], [])
        self.assertEqual(res["subnets"], [])
        self.assertEqual(res["networks"], [])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(len(delete_cmds), 0)

    def test_plant_resource_with_unparseable_or_missing_timestamp_treated_as_old(self):
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd and "networks" in cmd and "subnets" not in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "bench-vpc-notime",
                        "description": self.plant_desc,
                        "creationTimestamp": "",
                    }]),
                    stderr="",
                )
            if "list" in cmd and "subnets" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "bench-sub-notime",
                        "description": self.plant_desc,
                        "creationTimestamp": None,
                        "network": "https://www.googleapis.com/compute/v1/projects/my-project/global/networks/bench-vpc-notime",
                        "region": "https://www.googleapis.com/compute/v1/projects/my-project/regions/us-west4",
                    }]),
                    stderr="",
                )
            if "list" in cmd and "addresses" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "bench-addr-notime",
                        "description": self.plant_desc,
                        "creationTimestamp": "garbage-date",
                        "subnetwork": "https://www.googleapis.com/compute/v1/projects/my-project/regions/us-west4/subnetworks/bench-sub-notime",
                        "region": "https://www.googleapis.com/compute/v1/projects/my-project/regions/us-west4",
                    }]),
                    stderr="",
                )
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], ["bench-addr-notime"])
        self.assertEqual(res["subnets"], ["bench-sub-notime"])
        self.assertEqual(res["networks"], ["bench-vpc-notime"])

    def test_dry_run_executes_no_deletes(self):
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd and "networks" in cmd and "subnets" not in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "bench-net-1",
                        "description": self.plant_desc,
                        "creationTimestamp": self.old_ts,
                    }]),
                    stderr="",
                )
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout="[]", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", dry_run=True, runner=mock_runner, now=self.now)
        self.assertEqual(res["networks"], ["bench-net-1"])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(len(delete_cmds), 0)

    def test_dependency_chain_age_skew_deletes_all_resources(self):
        """Proves that younger addresses on an older plant network are swept together."""
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd:
                if "networks" in cmd and "subnets" not in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-vpc-skew",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                        }]),
                        stderr="",
                    )
                if "subnets" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-subnet-skew",
                            "description": self.plant_desc,
                            # Created 1 hour ago (younger than 4h threshold, but belonging to old network)
                            "creationTimestamp": self.recent_ts,
                            "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/bench-vpc-skew",
                            "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                        }]),
                        stderr="",
                    )
                if "addresses" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([
                            {
                                "name": "bench-addr-skew",
                                "description": self.plant_desc,
                                # Created 1 hour ago (younger than 4h threshold, but belonging to old network)
                                "creationTimestamp": self.recent_ts,
                                "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4/subnetworks/bench-subnet-skew",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                            },
                            {
                                "name": "bench-addr-global-skew",
                                "description": self.plant_desc,
                                "creationTimestamp": self.recent_ts,
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/bench-vpc-skew",
                            },
                        ]),
                        stderr="",
                    )
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], ["bench-addr-skew", "bench-addr-global-skew"])
        self.assertEqual(res["subnets"], ["bench-subnet-skew"])
        self.assertEqual(res["networks"], ["bench-vpc-skew"])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(len(delete_cmds), 4)
        self.assertIn("bench-addr-skew", delete_cmds[0])
        self.assertIn("bench-addr-global-skew", delete_cmds[1])
        self.assertIn("--global", delete_cmds[1])
        self.assertIn("bench-subnet-skew", delete_cmds[2])
        self.assertIn("bench-vpc-skew", delete_cmds[3])

    def test_active_network_protects_child_subnets_and_addresses(self):
        """Proves that a recent plant network keeps its subnets and addresses intact."""
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd:
                if "networks" in cmd and "subnets" not in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "active-vpc",
                            "description": self.plant_desc,
                            "creationTimestamp": self.recent_ts,
                        }]),
                        stderr="",
                    )
                if "subnets" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "active-subnet",
                            "description": self.plant_desc,
                            # Missing/None timestamp: would be treated as old if evaluated alone,
                            # but protected because parent network is recent.
                            "creationTimestamp": None,
                            "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/active-vpc",
                            "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                        }]),
                        stderr="",
                    )
                if "addresses" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([
                            {
                                "name": "active-addr",
                                "description": self.plant_desc,
                                "creationTimestamp": None,
                                "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4/subnetworks/active-subnet",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                            },
                            {
                                "name": "active-addr-net",
                                "description": self.plant_desc,
                                "creationTimestamp": None,
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/active-vpc",
                            },
                        ]),
                        stderr="",
                    )
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], [])
        self.assertEqual(res["subnets"], [])
        self.assertEqual(res["networks"], [])
        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(len(delete_cmds), 0)

    def test_addresses_differentiated_by_region_for_same_subnet_name(self):
        """Proves that addresses matching a subnet name in a different region on an active VPC are preserved."""
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd:
                if "networks" in cmd and "subnets" not in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([
                            {"name": "bench-vpc-old", "description": self.plant_desc, "creationTimestamp": self.old_ts},
                            {"name": "bench-vpc-active", "description": self.plant_desc, "creationTimestamp": self.recent_ts},
                        ]),
                        stderr="",
                    )
                if "subnets" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([
                            {
                                "name": "bench-sub",
                                "description": self.plant_desc,
                                "creationTimestamp": self.old_ts,
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/bench-vpc-old",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                            },
                            {
                                "name": "bench-sub",
                                "description": self.plant_desc,
                                "creationTimestamp": self.recent_ts,
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/bench-vpc-active",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-east1",
                            },
                        ]),
                        stderr="",
                    )
                if "addresses" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([
                            {
                                "name": "bench-addr-west",
                                "description": self.plant_desc,
                                "creationTimestamp": self.recent_ts,
                                "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4/subnetworks/bench-sub",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                            },
                            {
                                "name": "bench-addr-east",
                                "description": self.plant_desc,
                                "creationTimestamp": self.recent_ts,
                                "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-east1/subnetworks/bench-sub",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-east1",
                            },
                        ]),
                        stderr="",
                    )
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], ["bench-addr-west"])
        self.assertEqual(res["subnets"], ["bench-sub"])
        self.assertEqual(res["networks"], ["bench-vpc-old"])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        deleted_names = [cmd[cmd.index("delete") + 1] for cmd in delete_cmds]
        self.assertIn("bench-addr-west", deleted_names)
        self.assertNotIn("bench-addr-east", deleted_names)

    def test_address_with_subnetwork_url_without_region_field_derives_region_for_deletion(self):
        """Proves an address lacking region key derives region from subnetwork URL and deletes regionally."""
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd:
                if "networks" in cmd and "subnets" not in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-vpc-old",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                        }]),
                        stderr="",
                    )
                if "subnets" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-sub",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                            "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/bench-vpc-old",
                            "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                        }]),
                        stderr="",
                    )
                if "addresses" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([
                            # Matches selected subnet: region is in subnetwork URL, missing on address
                            {
                                "name": "bench-addr-no-region-key",
                                "description": self.plant_desc,
                                "creationTimestamp": self.recent_ts,
                                "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4/subnetworks/bench-sub",
                            },
                            # Has subnetwork URL in a different region: must NOT match selected subnet
                            {
                                "name": "bench-addr-other-region",
                                "description": self.plant_desc,
                                "creationTimestamp": self.recent_ts,
                                "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-east1/subnetworks/bench-sub",
                            },
                        ]),
                        stderr="",
                    )
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], ["bench-addr-no-region-key"])
        self.assertEqual(res["subnets"], ["bench-sub"])
        self.assertEqual(res["networks"], ["bench-vpc-old"])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        addr_del_cmd = next(cmd for cmd in delete_cmds if "bench-addr-no-region-key" in cmd)
        self.assertIn("--region=us-west4", addr_del_cmd)
        self.assertNotIn("--global", addr_del_cmd)

    def test_aged_plant_resources_under_non_plant_parent_are_deleted(self):
        """Proves that stamped subnets/addresses under non-plant parents (e.g. default VPC) are deleted by age."""
        commands_run = []

        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd:
                if "networks" in cmd and "subnets" not in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "default",
                            "description": "Default network for project",
                            "creationTimestamp": self.old_ts,
                        }]),
                        stderr="",
                    )
                if "subnets" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([
                            {
                                "name": "bench-sub",
                                "description": self.plant_desc,
                                "creationTimestamp": self.old_ts,
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                            },
                            {
                                "name": "standing-sub",
                                "description": "Standing non-plant subnet",
                                "creationTimestamp": self.old_ts,
                                "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
                                "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                            },
                        ]),
                        stderr="",
                    )
                if "addresses" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-addr-in-standing-sub",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                            "subnetwork": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4/subnetworks/standing-sub",
                            "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-west4",
                        }]),
                        stderr="",
                    )
            return mock.Mock(returncode=0, stdout="", stderr="")

        res = sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)
        self.assertEqual(res["addresses"], ["bench-addr-in-standing-sub"])
        self.assertEqual(res["subnets"], ["bench-sub"])
        self.assertEqual(res["networks"], [])

        delete_cmds = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertTrue(any("bench-addr-in-standing-sub" in cmd for cmd in delete_cmds))
        self.assertTrue(any("bench-sub" in cmd for cmd in delete_cmds))
        self.assertFalse(any("default" in cmd for cmd in delete_cmds))
        self.assertFalse(any("standing-sub" in cmd for cmd in delete_cmds))

    def test_sweep_project_terminated_attaches_partial_deletions(self):
        """Proves that a SIGTERM mid-sweep attaches accumulated deletions to Terminated."""
        def mock_runner(cmd, capture_output=True, text=True, check=False):
            if "list" in cmd:
                if "networks" in cmd and "subnets" not in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{"name": "bench-vpc-1", "description": self.plant_desc, "creationTimestamp": self.old_ts}]),
                        stderr="",
                    )
                if "subnets" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-sub-1",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                            "network": "bench-vpc-1",
                            "region": "us-west4",
                        }]),
                        stderr="",
                    )
                if "addresses" in cmd:
                    return mock.Mock(
                        returncode=0,
                        stdout=json.dumps([{
                            "name": "bench-addr-1",
                            "description": self.plant_desc,
                            "creationTimestamp": self.old_ts,
                            "region": "us-west4",
                        }]),
                        stderr="",
                    )
            if "addresses" in cmd and "delete" in cmd:
                return mock.Mock(returncode=0, stdout="", stderr="")
            if "subnets" in cmd and "delete" in cmd:
                raise sweep.Terminated("signal 15")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with self.assertRaises(sweep.Terminated) as ctx:
            sweep.sweep_project("my-project", max_age_hours=4.0, runner=mock_runner, now=self.now)

        del_counts = getattr(ctx.exception, "deleted", None)
        self.assertIsNotNone(del_counts)
        assert del_counts is not None
        self.assertEqual(del_counts["addresses"], ["bench-addr-1"])
        self.assertEqual(del_counts["subnets"], [])
        self.assertEqual(del_counts["networks"], [])

    def test_delete_failure_raises_sweep_error_at_end(self):
        def mock_runner(cmd, capture_output=True, text=True, check=False):
            if "list" in cmd and "addresses" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "locked-addr",
                        "description": self.plant_desc,
                        "creationTimestamp": self.old_ts,
                    }]),
                    stderr="",
                )
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout="[]", stderr="")
            if "delete" in cmd:
                return mock.Mock(returncode=1, stdout="", stderr="resourceInUseByAnotherResource")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.sweep_project("my-project", runner=mock_runner, now=self.now)
        self.assertIn("locked-addr", str(ctx.exception))
        self.assertIn("resourceInUseByAnotherResource", str(ctx.exception))

    def test_partial_deletion_failure_attaches_deleted_resources_to_sweep_error(self):
        def mock_runner(cmd, capture_output=True, text=True, check=False):
            if "list" in cmd and "addresses" in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "addr-1",
                        "description": self.plant_desc,
                        "creationTimestamp": self.old_ts,
                    }]),
                    stderr="",
                )
            if "list" in cmd and "networks" in cmd and "subnets" not in cmd:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps([{
                        "name": "net-1",
                        "description": self.plant_desc,
                        "creationTimestamp": self.old_ts,
                    }]),
                    stderr="",
                )
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout="[]", stderr="")
            if "delete" in cmd and "addresses" in cmd:
                return mock.Mock(returncode=0, stdout="", stderr="")
            if "delete" in cmd and "networks" in cmd:
                return mock.Mock(returncode=1, stdout="", stderr="networkInUse")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.sweep_project("my-project", runner=mock_runner, now=self.now)
        self.assertIn("net-1 (networkInUse)", str(ctx.exception))
        self.assertEqual(ctx.exception.deleted["addresses"], ["addr-1"])
        self.assertEqual(ctx.exception.deleted["networks"], [])


class AlertPolicySweepTest(unittest.TestCase):
    """The alert-policy step (#3797): labelled, aged policies go; nothing else does."""

    def setUp(self):
        self.now = datetime(2026, 10, 22, 12, 0, 0, tzinfo=timezone.utc)
        self.old_ts = (self.now - timedelta(hours=6)).isoformat()
        self.recent_ts = (self.now - timedelta(hours=1)).isoformat()
        self.policies = [
            {
                "name": "projects/p/alertPolicies/111",
                "displayName": "ka-bench orbital-checkout restart storm",
                "userLabels": {"managed-by": "kube-agents-bench", "build-id": "1"},
                "creationRecord": {"mutateTime": self.old_ts},
            },
            {
                "name": "projects/p/alertPolicies/222",
                "displayName": "ka-bench orbital-checkout restart storm",
                "userLabels": {"managed-by": "kube-agents-bench", "build-id": "2"},
                "creationRecord": {"mutateTime": self.recent_ts},
            },
            {
                "name": "projects/p/alertPolicies/333",
                "displayName": "someone's real policy",
                "userLabels": {"team": "checkout"},
                "creationRecord": {"mutateTime": self.old_ts},
            },
            {
                "name": "projects/p/alertPolicies/444",
                "displayName": "no labels at all",
                "creationRecord": {"mutateTime": self.old_ts},
            },
        ]

    def runner_for(self, policies, commands_run, list_rc=0, delete_rc=0):
        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if cmd[:3] == ["gcloud", "monitoring", "policies"] and "list" in cmd:
                return mock.Mock(returncode=list_rc, stdout=json.dumps(policies), stderr="denied" if list_rc else "")
            if "list" in cmd:
                return mock.Mock(returncode=0, stdout="[]", stderr="")
            if cmd[:3] == ["gcloud", "monitoring", "policies"]:
                return mock.Mock(returncode=delete_rc, stdout="", stderr="boom" if delete_rc else "")
            return mock.Mock(returncode=0, stdout="", stderr="")
        return mock_runner

    def test_fixture_stack_carries_the_label_the_sweep_matches(self):
        stack = _REPO_ROOT / "bench" / "tf" / "prebuilt" / "monitoring-alert-policy" / "main.tf"
        content = stack.read_text(encoding="utf-8")
        match = re.search(r'(?m)^\s*managed-by\s*=\s*"([^"]+)"', content)
        self.assertIsNotNone(match, "user_labels.managed-by must be set in the fixture stack")
        assert match is not None
        self.assertTrue(sweep.matches_plant_labels({sweep.PLANT_LABEL_KEY: match.group(1)}))

    def test_labelled_aged_policy_is_deleted_by_full_name_and_others_survive(self):
        commands_run = []
        res = sweep.sweep_project(
            "p", max_age_hours=4.0, runner=self.runner_for(self.policies, commands_run), now=self.now)
        self.assertEqual(res["alert_policies"], ["111"])
        self.assertEqual(res["addresses"], [])
        deletes = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(deletes, [[
            "gcloud", "monitoring", "policies", "delete", "projects/p/alertPolicies/111",
            "--project=p", "--quiet",
        ]])

    def test_policy_list_runs_after_the_compute_deletes(self):
        commands_run = []
        sweep.sweep_project("p", runner=self.runner_for([], commands_run), now=self.now)
        kinds = [cmd[1] for cmd in commands_run if "list" in cmd]
        self.assertEqual(kinds, ["container"] + ["compute"] * 10 + ["monitoring"])
        self.assertEqual(
            commands_run[-1], ["gcloud", "monitoring", "policies", "list", "--project=p", "--format=json"])

    def test_missing_creation_record_is_treated_as_old(self):
        commands_run = []
        policies = [{"name": "projects/p/alertPolicies/555", "userLabels": {"managed-by": "kube-agents-bench"}}]
        res = sweep.sweep_project("p", runner=self.runner_for(policies, commands_run), now=self.now)
        self.assertEqual(res["alert_policies"], ["555"])

    def test_dry_run_lists_and_deletes_nothing(self):
        commands_run = []
        res = sweep.sweep_project(
            "p", dry_run=True, runner=self.runner_for(self.policies, commands_run), now=self.now)
        self.assertEqual(res["alert_policies"], ["111"])
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [])

    def test_refused_policy_list_fails_the_project_after_the_compute_sweep(self):
        """A role without the Monitoring permissions: the Compute sweep still runs,
        its deletes stay in the error's `deleted`, and the refusal is the failure."""
        commands_run = []
        old_net = {"name": "bench-vpc-1", "description": "kube-agents-bench plant", "creationTimestamp": self.old_ts}

        def runner(cmd, capture_output=True, text=True, check=False):
            if cmd[1] == "compute" and "networks" in cmd and "subnets" not in cmd and "list" in cmd:
                commands_run.append(cmd)
                return mock.Mock(returncode=0, stdout=json.dumps([old_net]), stderr="")
            return self.runner_for([], commands_run, list_rc=1)(cmd, capture_output, text, check)

        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.sweep_project("p", runner=runner, now=self.now)
        self.assertIn("alert_policies: list (could not list alert policies in p: denied)", str(ctx.exception))
        self.assertEqual(ctx.exception.deleted["networks"], ["bench-vpc-1"])
        self.assertEqual(sweep._counts(ctx.exception.deleted), {**_zero_counts(), "networks": 1})
        self.assertEqual([cmd[1] for cmd in commands_run if "list" in cmd], ["container"] + ["compute"] * 10 + ["monitoring"])

    def test_nine_fractional_digit_creation_time_is_gated_by_age(self):
        # A protobuf Timestamp as the Monitoring API writes it; fromisoformat
        # before Python 3.11 rejects more than six fractional digits.
        recent = "2026-10-22T11:30:00.123456789Z"
        self.assertFalse(sweep.is_older_than(recent, 4.0, now=self.now))
        self.assertTrue(sweep.is_older_than("2026-10-22T01:00:00.123456789Z", 4.0, now=self.now))
        commands_run = []
        policies = [{"name": "projects/p/alertPolicies/666", "userLabels": {"managed-by": "kube-agents-bench"},
                     "creationRecord": {"mutateTime": recent}}]
        res = sweep.sweep_project("p", runner=self.runner_for(policies, commands_run), now=self.now)
        self.assertEqual(res["alert_policies"], [])

    def test_delete_failure_is_reported_and_keeps_the_rest(self):
        commands_run = []
        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.sweep_project(
                "p", runner=self.runner_for(self.policies, commands_run, delete_rc=1), now=self.now)
        self.assertIn("alert_policies: 111 (boom)", str(ctx.exception))
        self.assertEqual(ctx.exception.deleted["alert_policies"], [])

    def test_counts_include_policies_and_tolerate_the_old_shape(self):
        self.assertEqual(
            sweep._counts({"addresses": [], "subnets": [], "networks": [], "alert_policies": ["111"]}),
            {**_zero_counts(), "alert_policies": 1})
        self.assertEqual(
            sweep._counts({"addresses": ["a"], "subnets": [], "networks": []}),
            {**_zero_counts(), "addresses": 1})
        self.assertIsNone(sweep._counts({"addresses": [], "subnets": [], "networks": []}))


def _zero_counts():
    return {key: 0 for key in sweep.KIND_KEYS}


REGION = "https://www.googleapis.com/compute/v1/projects/p/regions/us-central1"
NETWORK_URL = "https://www.googleapis.com/compute/v1/projects/p/global/networks/"
PLANT = "kube-agents-bench plant (networking-psc-routing-deadlock-baseline); safe to delete when no eval run holds the infra lock"
LABELS = {"managed-by": "kube-agents-bench", "build-id": "7"}


class ChainSweepTest(unittest.TestCase):
    """The five kinds a per-run PSC plant and a cluster plant leave: clusters first, then
    the load-balancing chain in the order each link holds the next, each by
    its rule-8 mark, nothing else touched."""

    def setUp(self):
        self.now = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)
        self.old_ts = (self.now - timedelta(hours=6)).isoformat()
        self.young_ts = (self.now - timedelta(minutes=10)).isoformat()
        self.recent_ts = (self.now - timedelta(hours=1)).isoformat()

    def chain(self, ts, network_ts=None):
        """The S31 stack's objects: producer and consumer networks, the chain between them."""
        network_ts = network_ts or ts
        return {
            "clusters": [{
                "name": "ka-bench-s27-7", "location": "us-central1-a", "status": "RUNNING",
                "resourceLabels": {"managed-by": "kube-agents-bench"}, "createTime": ts,
                "nodeConfig": {"serviceAccount": "gke-nodes-ka-bench-s-ab12cd@p.iam.gserviceaccount.com"},
            }],
            "networks": [
                {"name": "psc-producer", "description": PLANT, "creationTimestamp": network_ts},
                {"name": "psc-consumer", "description": PLANT, "creationTimestamp": network_ts},
            ],
            "subnets": [
                {"name": "psc-producer-sub", "description": PLANT, "creationTimestamp": ts, "region": REGION,
                 "network": NETWORK_URL + "psc-producer"},
                {"name": "psc-nat", "description": PLANT, "creationTimestamp": ts, "region": REGION,
                 "network": NETWORK_URL + "psc-producer"},
                {"name": "psc-consumer-sub", "description": PLANT, "creationTimestamp": ts, "region": REGION,
                 "network": NETWORK_URL + "psc-consumer"},
            ],
            "addresses": [{
                "name": "psc-endpoint-ip", "description": PLANT, "labels": LABELS, "creationTimestamp": ts,
                "region": REGION, "network": NETWORK_URL + "psc-consumer",
                "subnetwork": REGION + "/subnetworks/psc-consumer-sub",
            }],
            "forwarding-rules": [
                {"name": "psc-endpoint", "description": PLANT, "labels": LABELS, "creationTimestamp": ts,
                 "region": REGION, "network": NETWORK_URL + "psc-consumer",
                 "target": REGION + "/serviceAttachments/psc-sa"},
                {"name": "psc-producer-fr", "description": PLANT, "labels": LABELS, "creationTimestamp": ts,
                 "region": REGION, "network": NETWORK_URL + "psc-producer",
                 "loadBalancingScheme": "INTERNAL", "backendService": REGION + "/backendServices/psc-bs"},
            ],
            "service-attachments": [{
                "name": "psc-sa", "description": PLANT, "creationTimestamp": ts, "region": REGION,
                "targetService": REGION + "/forwardingRules/psc-producer-fr",
            }],
            "backend-services": [{
                "name": "psc-bs", "description": PLANT, "creationTimestamp": ts, "region": REGION,
                "network": NETWORK_URL + "psc-producer", "loadBalancingScheme": "INTERNAL",
                "healthChecks": [REGION + "/healthChecks/psc-hc"],
            }],
            "health-checks": [{
                "name": "psc-hc", "description": PLANT, "creationTimestamp": ts, "region": REGION,
            }],
        }

    def runner_for(self, listed, commands_run, refuse=(), delete_rc=0):
        """A gcloud that lists `listed` by kind and refuses the kinds in `refuse`."""
        def mock_runner(cmd, capture_output=True, text=True, check=False):
            commands_run.append(cmd)
            if "list" in cmd:
                if cmd[1] == "container":
                    kind = "clusters"
                elif cmd[1] == "monitoring":
                    kind = "policies"
                elif cmd[2] == "networks" and cmd[3] == "subnets":
                    kind = "subnets"
                else:
                    kind = cmd[2]
                if kind in refuse:
                    return mock.Mock(returncode=1, stdout="", stderr="denied")
                return mock.Mock(returncode=0, stdout=json.dumps(listed.get(kind, [])), stderr="")
            return mock.Mock(returncode=delete_rc, stdout="", stderr="boom" if delete_rc else "")
        return mock_runner

    def test_clusters_then_the_psc_chain_go_before_the_four_kinds(self):
        commands_run = []
        res = sweep.sweep_project(
            "p", max_age_hours=4.0, runner=self.runner_for(self.chain(self.old_ts), commands_run), now=self.now)
        deletes = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(deletes[:6], [
            ["gcloud", "container", "clusters", "delete", "ka-bench-s27-7",
             "--project=p", "--location=us-central1-a", "--async", "--quiet"],
            ["gcloud", "compute", "forwarding-rules", "delete", "psc-endpoint", "--project=p", "--region=us-central1", "--quiet"],
            ["gcloud", "compute", "service-attachments", "delete", "psc-sa", "--project=p", "--region=us-central1", "--quiet"],
            ["gcloud", "compute", "forwarding-rules", "delete", "psc-producer-fr", "--project=p", "--region=us-central1", "--quiet"],
            ["gcloud", "compute", "backend-services", "delete", "psc-bs", "--project=p", "--region=us-central1", "--quiet"],
            ["gcloud", "compute", "health-checks", "delete", "psc-hc", "--project=p", "--region=us-central1", "--quiet"],
        ])
        self.assertEqual([cmd[2] for cmd in deletes[6:]], ["addresses", "networks", "networks", "networks", "networks", "networks"])
        self.assertEqual(res["clusters"], ["ka-bench-s27-7"])
        self.assertEqual(res["forwarding_rules"], ["psc-endpoint", "psc-producer-fr"])
        self.assertEqual(res["service_attachments"], ["psc-sa"])
        self.assertEqual(res["backend_services"], ["psc-bs"])
        self.assertEqual(res["health_checks"], ["psc-hc"])
        self.assertEqual(res["networks"], ["psc-producer", "psc-consumer"])
        self.assertEqual(res[sweep.ORPHANED_ACCOUNTS_KEY], ["gke-nodes-ka-bench-s-ab12cd@p.iam.gserviceaccount.com"])
        self.assertEqual([cmd[1] for cmd in commands_run if "list" in cmd], ["container"] + ["compute"] * 10 + ["monitoring"])

    def test_unmarked_endpoints_young_plants_and_a_deleting_cluster_survive(self):
        """The mark comes before every other rule: an unmarked object on a selected
        plant network, a cluster with another managed-by value, and the fleet's
        standing objects survive; only the old plant network itself goes."""
        listed = {
            "networks": [{"name": "psc-producer", "description": PLANT, "creationTimestamp": self.old_ts}],
            "clusters": [
                {"name": "agent-harness-dev-cluster", "location": "us-central1", "status": "RUNNING",
                 "resourceLabels": None, "createTime": self.old_ts, "nodeConfig": {"serviceAccount": "default"}},
                # The seeded fleet's shape: the key is there, the value is another product's.
                {"name": "seeded-b", "location": "us-central1-a", "status": "RUNNING",
                 "resourceLabels": {"managed-by": "kube-agents-seeded-fleet", "environment": "seeded"},
                 "createTime": self.old_ts},
                {"name": "ka-bench-young", "location": "us-central1-a", "status": "RUNNING",
                 "resourceLabels": {"managed-by": "kube-agents-bench"}, "createTime": self.recent_ts},
                {"name": "ka-bench-going", "location": "us-central1-a", "status": "STOPPING",
                 "resourceLabels": {"managed-by": "kube-agents-bench"}, "createTime": self.old_ts},
            ],
            "forwarding-rules": [
                # An Autopilot cluster's own PSC endpoint: no description, no labels.
                {"name": "gk3-agent-harness-dev-cluster-4753b4b0-f29b28c8-pe", "creationTimestamp": self.old_ts,
                 "region": REGION, "network": NETWORK_URL + "default",
                 "target": "https://www.googleapis.com/compute/v1/projects/a4f8a8f2f677f5af0p-tp/regions/us-central1/serviceAttachments/gke-sa"},
                # A plant rule under no plant network, younger than the gate.
                {"name": "psc-endpoint", "description": PLANT, "labels": LABELS, "creationTimestamp": self.recent_ts,
                 "region": REGION, "network": NETWORK_URL + "default", "target": REGION + "/serviceAttachments/x"},
                # An unmarked rule on the selected plant network: the mark decides, not the parent.
                {"name": "shared-fr", "creationTimestamp": self.old_ts, "region": REGION,
                 "network": NETWORK_URL + "psc-producer", "backendService": REGION + "/backendServices/shared-bs"},
            ],
            # The seeded fleet's standing objects, and an unmarked one on the plant network: no description.
            "backend-services": [
                {"name": "drain-timeout-seeded-b", "creationTimestamp": self.old_ts,
                 "healthChecks": ["https://www.googleapis.com/compute/v1/projects/p/global/healthChecks/drain-timeout-seeded-b"]},
                {"name": "shared-bs", "creationTimestamp": self.old_ts, "region": REGION, "network": NETWORK_URL + "psc-producer"},
            ],
            "health-checks": [{"name": "drain-timeout-seeded-b", "creationTimestamp": self.old_ts}],
        }
        commands_run = []
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            res = sweep.sweep_project("p", max_age_hours=4.0, runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [
            ["gcloud", "compute", "networks", "delete", "psc-producer", "--project=p", "--quiet"]])
        self.assertEqual({key: value for key, value in res.items() if value}, {"networks": ["psc-producer"]})
        self.assertIn("skipping cluster ka-bench-going: already deleting", out.getvalue())

    def test_a_rule_marked_by_the_label_alone_is_a_plant(self):
        listed = {"forwarding-rules": [{"name": "labelled-fr", "labels": LABELS, "creationTimestamp": self.old_ts,
                                        "region": REGION, "network": NETWORK_URL + "default"}]}
        commands_run = []
        res = sweep.sweep_project("p", max_age_hours=4.0, runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual(res["forwarding_rules"], ["labelled-fr"])

    def test_a_selected_network_takes_its_young_chain_and_a_young_network_protects_it(self):
        commands_run = []
        res = sweep.sweep_project(
            "p", max_age_hours=4.0,
            runner=self.runner_for(self.chain(self.young_ts, network_ts=self.old_ts), commands_run), now=self.now)
        self.assertEqual(res["forwarding_rules"], ["psc-endpoint", "psc-producer-fr"])
        self.assertEqual(res["service_attachments"], ["psc-sa"])
        self.assertEqual(res["backend_services"], ["psc-bs"])
        self.assertEqual(res["health_checks"], ["psc-hc"])
        self.assertEqual(res["networks"], ["psc-producer", "psc-consumer"])

        commands_run = []
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            res = sweep.sweep_project(
                "p", max_age_hours=4.0,
                runner=self.runner_for(self.chain(self.old_ts, network_ts=self.recent_ts), commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd and cmd[1] == "compute"], [])
        for line in (
            "skipping forwarding rule psc-endpoint: parent plant psc-consumer is younger than 4.0h",
            "skipping forwarding rule psc-producer-fr: parent plant psc-producer is younger than 4.0h",
            "skipping service attachment psc-sa: parent plant psc-producer-fr is younger than 4.0h",
            "skipping backend service psc-bs: parent plant psc-producer is younger than 4.0h",
            "skipping health check psc-hc: parent plant psc-bs is younger than 4.0h",
        ):
            self.assertIn(line, out.getvalue())
        self.assertEqual(res["clusters"], ["ka-bench-s27-7"])

    def test_global_rule_backend_service_and_health_check_use_global(self):
        listed = {
            "forwarding-rules": [{"name": "ext-fr", "description": PLANT, "creationTimestamp": self.old_ts,
                                  "target": "https://www.googleapis.com/compute/v1/projects/p/global/targetHttpProxies/ext"}],
            "backend-services": [{"name": "ext-bs", "description": PLANT, "creationTimestamp": self.old_ts,
                                  "healthChecks": ["https://www.googleapis.com/compute/v1/projects/p/global/healthChecks/ext-hc"]}],
            "health-checks": [{"name": "ext-hc", "description": PLANT, "creationTimestamp": self.old_ts}],
        }
        commands_run = []
        sweep.sweep_project("p", max_age_hours=4.0, runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [
            ["gcloud", "compute", "forwarding-rules", "delete", "ext-fr", "--project=p", "--global", "--quiet"],
            ["gcloud", "compute", "backend-services", "delete", "ext-bs", "--project=p", "--global", "--quiet"],
            ["gcloud", "compute", "health-checks", "delete", "ext-hc", "--project=p", "--global", "--quiet"],
        ])

    def test_dry_run_lists_the_five_kinds_and_deletes_nothing(self):
        commands_run = []
        res = sweep.sweep_project(
            "p", max_age_hours=4.0, dry_run=True, runner=self.runner_for(self.chain(self.old_ts), commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [])
        self.assertEqual(res["clusters"], ["ka-bench-s27-7"])
        self.assertEqual(res["forwarding_rules"], ["psc-endpoint", "psc-producer-fr"])
        self.assertEqual(res["health_checks"], ["psc-hc"])
        self.assertNotIn(sweep.ORPHANED_ACCOUNTS_KEY, res)

    def test_refused_cluster_list_is_the_failure_and_the_rest_still_sweeps(self):
        commands_run = []
        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.sweep_project(
                "p", max_age_hours=4.0,
                runner=self.runner_for(self.chain(self.old_ts), commands_run, refuse=("clusters",)), now=self.now)
        self.assertIn("clusters: list (could not list clusters in p: denied)", str(ctx.exception))
        self.assertEqual(ctx.exception.deleted["clusters"], [])
        self.assertEqual(ctx.exception.deleted["service_attachments"], ["psc-sa"])
        self.assertEqual(ctx.exception.deleted["networks"], ["psc-producer", "psc-consumer"])
        self.assertEqual([cmd[1] for cmd in commands_run if "list" in cmd], ["container"] + ["compute"] * 10 + ["monitoring"])

    def test_a_chain_delete_failure_is_reported_and_the_rest_still_sweeps(self):
        commands_run = []

        def runner(cmd, capture_output=True, text=True, check=False):
            if "delete" in cmd and cmd[2] == "service-attachments":
                commands_run.append(cmd)
                return mock.Mock(returncode=1, stdout="", stderr="in use")
            return self.runner_for(self.chain(self.old_ts), commands_run)(cmd, capture_output, text, check)

        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.sweep_project("p", max_age_hours=4.0, runner=runner, now=self.now)
        self.assertIn("service_attachments: psc-sa (in use)", str(ctx.exception))
        self.assertEqual(ctx.exception.deleted["service_attachments"], [])
        self.assertEqual(ctx.exception.deleted["health_checks"], ["psc-hc"])

    def test_counts_and_the_exception_default_carry_every_kind(self):
        self.assertEqual(sweep.SweepError("x").deleted, sweep.empty_kinds())
        self.assertEqual(list(sweep.empty_kinds()), [
            "clusters", "instances", "forwarding_rules", "service_attachments", "backend_services",
            "security_policies", "health_checks", "routers", "addresses", "subnets", "peerings", "networks",
            "alert_policies"])
        self.assertEqual(
            sweep._counts({**sweep.empty_kinds(), "clusters": ["a"], sweep.ORPHANED_ACCOUNTS_KEY: ["sa"]}),
            {**_zero_counts(), "clusters": 1})


class NetworkingPlantSweepTest(unittest.TestCase):
    """The kinds a networking or GCE stack may plant: a VM and a router on a plant network, two
    peered plant networks, and a security policy a plant backend service names. The VM, the router
    and the peerings go before their network; the security policy goes after its backend service."""

    # The chain tests' clock and fake gcloud, without running their tests a second time.
    setUp = ChainSweepTest.setUp
    runner_for = ChainSweepTest.runner_for

    def plants(self, ts):
        zone = "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a"
        return {
            "networks": [
                {"name": "nat-vpc", "description": PLANT, "creationTimestamp": ts},
                {"name": "mtu-a", "description": PLANT, "creationTimestamp": ts,
                 "peerings": [{"name": "a-to-b"}]},
                {"name": "mtu-b", "description": PLANT, "creationTimestamp": ts,
                 "peerings": [{"name": "b-to-a"}]},
            ],
            "instances": [{
                "name": "nat-vm", "description": PLANT, "creationTimestamp": ts, "zone": zone,
                "networkInterfaces": [{"network": NETWORK_URL + "nat-vpc"}],
            }],
            "routers": [{
                "name": "nat-router", "description": PLANT, "creationTimestamp": ts, "region": REGION,
                "network": NETWORK_URL + "nat-vpc",
            }],
            "backend-services": [{
                "name": "armor-bs", "description": PLANT, "creationTimestamp": ts,
                "securityPolicy": "https://www.googleapis.com/compute/v1/projects/p/global/securityPolicies/armor",
            }],
            "security-policies": [{"name": "armor", "description": PLANT, "creationTimestamp": ts}],
        }

    def test_a_killed_networking_run_is_swept_in_dependency_order(self):
        commands_run = []
        res = sweep.sweep_project(
            "p", runner=self.runner_for(self.plants(self.old_ts), commands_run), now=self.now)
        deletes = [cmd for cmd in commands_run if "delete" in cmd]
        self.assertEqual(deletes, [
            ["gcloud", "compute", "instances", "delete", "nat-vm", "--project=p", "--zone=us-central1-a", "--quiet"],
            ["gcloud", "compute", "backend-services", "delete", "armor-bs", "--project=p", "--global", "--quiet"],
            ["gcloud", "compute", "security-policies", "delete", "armor", "--project=p", "--global", "--quiet"],
            ["gcloud", "compute", "routers", "delete", "nat-router", "--project=p", "--region=us-central1", "--quiet"],
            ["gcloud", "compute", "networks", "peerings", "delete", "a-to-b", "--network=mtu-a", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "peerings", "delete", "b-to-a", "--network=mtu-b", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "delete", "nat-vpc", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "delete", "mtu-a", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "delete", "mtu-b", "--project=p", "--quiet"],
        ])
        self.assertEqual(
            (res["instances"], res["routers"], res["security_policies"], res["peerings"]),
            (["nat-vm"], ["nat-router"], ["armor"], ["a-to-b", "b-to-a"]))

    def test_a_young_plant_network_keeps_its_vm_router_and_peerings(self):
        commands_run = []
        listed = self.plants(self.old_ts)
        for net in listed["networks"]:
            net["creationTimestamp"] = self.young_ts
        for kind in ("instances", "routers"):
            listed[kind][0]["creationTimestamp"] = self.old_ts
        sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        gone = [cmd[2] for cmd in commands_run if "delete" in cmd]
        self.assertNotIn("instances", gone)
        self.assertNotIn("routers", gone)
        self.assertNotIn("peerings", [cmd[3] for cmd in commands_run if "delete" in cmd and cmd[2] == "networks"])

    def test_an_object_without_the_plant_mark_is_never_touched(self):
        commands_run = []
        listed = self.plants(self.old_ts)
        for kind in ("instances", "routers", "security-policies"):
            listed[kind][0]["description"] = "someone's own"
        sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        gone = {cmd[2] for cmd in commands_run if "delete" in cmd}
        self.assertTrue(gone.isdisjoint({"instances", "routers", "security-policies"}), gone)

    def test_a_bench_clusters_node_vm_is_never_deleted_by_its_label(self):
        # A per-run cluster's nodes carry managed-by=kube-agents-bench and no plant
        # description; they belong to the cluster's delete, not to the instance sweep.
        commands_run = []
        listed = self.plants(self.old_ts)
        listed["instances"].append({
            "name": "gke-ka-bench-s27-7-default-pool-1a2b", "labels": LABELS, "creationTimestamp": self.old_ts,
            "zone": "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a",
            "networkInterfaces": [{"network": NETWORK_URL + "default"}],
        })
        res = sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual(res["instances"], ["nat-vm"])
        self.assertEqual(
            [cmd[4] for cmd in commands_run if "delete" in cmd and cmd[2] == "instances"], ["nat-vm"])

    def test_a_refused_list_of_a_new_kind_is_that_kinds_failure_and_the_rest_sweeps(self):
        for noun, key in (("instances", "instances"), ("routers", "routers"), ("security-policies", "security_policies")):
            with self.subTest(kind=key):
                commands_run = []
                with self.assertRaises(sweep.SweepError) as ctx:
                    sweep.sweep_project(
                        "p", runner=self.runner_for(self.plants(self.old_ts), commands_run, refuse=(noun,)),
                        now=self.now)
                self.assertIn(f"{key}: list", str(ctx.exception))
                self.assertEqual(ctx.exception.deleted[key], [])
                self.assertEqual(ctx.exception.deleted["networks"], ["nat-vpc", "mtu-a", "mtu-b"])

    def test_dry_run_names_the_new_kinds_and_deletes_nothing(self):
        commands_run = []
        res = sweep.sweep_project(
            "p", dry_run=True, runner=self.runner_for(self.plants(self.old_ts), commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [])
        self.assertEqual(
            (res["instances"], res["routers"], res["security_policies"], res["peerings"]),
            (["nat-vm"], ["nat-router"], ["armor"], ["a-to-b", "b-to-a"]))

    def test_a_failed_peering_delete_is_reported_and_the_rest_still_sweeps(self):
        commands_run = []

        def runner(cmd, capture_output=True, text=True, check=False):
            if "delete" in cmd and cmd[3] == "peerings" and cmd[5] == "a-to-b":
                commands_run.append(cmd)
                return mock.Mock(returncode=1, stdout="", stderr="in use")
            return self.runner_for(self.plants(self.old_ts), commands_run)(cmd, capture_output, text, check)

        with self.assertRaises(sweep.SweepError) as ctx:
            sweep.sweep_project("p", runner=runner, now=self.now)
        self.assertIn("peerings: a-to-b (in use)", str(ctx.exception))
        self.assertEqual(ctx.exception.deleted["peerings"], ["b-to-a"])
        self.assertEqual(ctx.exception.deleted["networks"], ["nat-vpc", "mtu-a", "mtu-b"])

    def test_a_security_policy_goes_by_its_backend_service_not_its_own_age(self):
        # A young policy under an old backend service goes with it.
        listed = self.plants(self.old_ts)
        listed["security-policies"][0]["creationTimestamp"] = self.young_ts
        res = sweep.sweep_project("p", runner=self.runner_for(listed, []), now=self.now)
        self.assertEqual(res["security_policies"], ["armor"])

        # An old policy under a young backend service stays with it.
        listed = self.plants(self.old_ts)
        listed["backend-services"][0]["creationTimestamp"] = self.young_ts
        commands_run = []
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            res = sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual((res["backend_services"], res["security_policies"]), ([], []))
        self.assertIn("skipping security policy armor: parent plant armor-bs is younger than 4.0h", out.getvalue())

    def test_a_regional_security_policy_is_deleted_in_its_region(self):
        listed = {"security-policies": [
            {"name": "armor-regional", "description": PLANT, "creationTimestamp": self.old_ts, "region": REGION}]}
        commands_run = []
        sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [
            ["gcloud", "compute", "security-policies", "delete", "armor-regional",
             "--project=p", "--region=us-central1", "--quiet"]])

    def vm(self, ts, *nics):
        zone = "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a"
        return {"name": "vm", "description": PLANT, "creationTimestamp": ts, "zone": zone,
                "networkInterfaces": [dict(nic) for nic in nics]}

    def deleted_names(self, listed, noun):
        commands_run = []
        sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        return [cmd[4] for cmd in commands_run if "delete" in cmd and cmd[2] == noun]

    def test_a_young_vm_in_an_old_plant_subnet_on_a_standing_network_goes_before_it(self):
        listed = {
            "subnets": [{"name": "sub", "description": PLANT, "creationTimestamp": self.old_ts,
                         "region": REGION, "network": NETWORK_URL + "default"}],
            "instances": [self.vm(self.young_ts, {
                "network": NETWORK_URL + "default", "subnetwork": REGION + "/subnetworks/sub"})],
        }
        commands_run = []
        sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        deletes = [cmd[2:5] for cmd in commands_run if "delete" in cmd]
        self.assertEqual(deletes, [["instances", "delete", "vm"], ["networks", "subnets", "delete"]])

    def test_a_vm_in_a_young_plant_subnet_is_protected(self):
        listed = {
            "subnets": [{"name": "sub", "description": PLANT, "creationTimestamp": self.young_ts,
                         "region": REGION, "network": NETWORK_URL + "default"}],
            "instances": [self.vm(self.old_ts, {
                "network": NETWORK_URL + "default", "subnetwork": REGION + "/subnetworks/sub"})],
        }
        self.assertEqual(self.deleted_names(listed, "instances"), [])

    def test_every_interface_of_a_vm_counts(self):
        old_net = {"name": "old-vpc", "description": PLANT, "creationTimestamp": self.old_ts}
        young_net = {"name": "young-vpc", "description": PLANT, "creationTimestamp": self.young_ts}
        listed = {"networks": [old_net, young_net]}
        # nic1 on a selected plant network takes a young VM with it.
        listed["instances"] = [self.vm(self.young_ts, {"network": NETWORK_URL + "default"},
                                       {"network": NETWORK_URL + "old-vpc"})]
        self.assertEqual(self.deleted_names(listed, "instances"), ["vm"])
        # nic1 on a young plant network protects a VM whose nic0 is on a selected one.
        listed["instances"] = [self.vm(self.old_ts, {"network": NETWORK_URL + "old-vpc"},
                                       {"network": NETWORK_URL + "young-vpc"})]
        self.assertEqual(self.deleted_names(listed, "instances"), [])

    def holders(self, **policy_refs):
        """Two backend services; `policy_refs` maps a name to its fields."""
        return [{"name": name, "description": PLANT, "creationTimestamp": ts_, **fields}
                for name, (ts_, fields) in policy_refs.items()]

    def test_a_policy_two_backends_share_waits_for_the_younger_one(self):
        ref = "https://www.googleapis.com/compute/v1/projects/p/global/securityPolicies/armor"
        policy = [{"name": "armor", "description": PLANT, "creationTimestamp": self.old_ts}]
        for order in ((self.old_ts, self.young_ts), (self.young_ts, self.old_ts)):
            listed = {
                "backend-services": self.holders(
                    a=(order[0], {"securityPolicy": ref}), b=(order[1], {"securityPolicy": ref})),
                "security-policies": policy}
            self.assertEqual(self.deleted_names(listed, "security-policies"), [], order)
        listed["backend-services"] = self.holders(
            a=(self.old_ts, {"securityPolicy": ref}), b=(self.old_ts, {"securityPolicy": ref}))
        self.assertEqual(self.deleted_names(listed, "security-policies"), ["armor"])

    def test_an_edge_security_policy_goes_with_its_backend_service(self):
        ref = "https://www.googleapis.com/compute/v1/projects/p/global/securityPolicies/edge"
        listed = {
            "backend-services": self.holders(bs=(self.old_ts, {"edgeSecurityPolicy": ref})),
            "security-policies": [{"name": "edge", "description": PLANT, "creationTimestamp": self.young_ts}]}
        self.assertEqual(self.deleted_names(listed, "security-policies"), ["edge"])

    def test_a_global_holder_does_not_speak_for_a_regional_policy_of_the_same_name(self):
        ref = "https://www.googleapis.com/compute/v1/projects/p/global/securityPolicies/armor"
        listed = {
            "backend-services": self.holders(bs=(self.old_ts, {"securityPolicy": ref})),
            "security-policies": [
                {"name": "armor", "description": PLANT, "creationTimestamp": self.young_ts, "region": REGION}]}
        self.assertEqual(self.deleted_names(listed, "security-policies"), [])

    def test_the_half_another_network_holds_towards_a_swept_network_goes_too(self):
        other_project = "https://www.googleapis.com/compute/v1/projects/other/global/networks/"
        suffix_project = "https://www.googleapis.com/compute/v1/projects/x-p/global/networks/"
        listed = {"networks": [
            # A standing network: no mark, never deleted. Only its half towards the
            # swept plant network goes; a same-named network of another project
            # (one whose id ends in this project's too), a network whose name ends
            # in the swept one's, a young plant network and a network that is no
            # plant keep theirs.
            {"name": "default", "creationTimestamp": self.old_ts, "peerings": [
                {"name": "default-to-mtu", "network": NETWORK_URL + "mtu-a"},
                {"name": "default-to-other-project", "network": other_project + "mtu-a"},
                {"name": "default-to-suffix-project", "network": suffix_project + "mtu-a"},
                {"name": "default-to-suffix-name", "network": NETWORK_URL + "x-mtu-a"},
                {"name": "default-to-young", "network": NETWORK_URL + "mtu-young"},
                {"name": "default-to-shared", "network": NETWORK_URL + "shared-vpc"},
            ]},
            {"name": "mtu-a", "description": PLANT, "creationTimestamp": self.old_ts,
             "peerings": [{"name": "mtu-to-default", "network": NETWORK_URL + "default"}]},
            # A plant network still young stays, and so does its half towards a
            # network that stays; its half towards the swept one goes.
            {"name": "mtu-young", "description": PLANT, "creationTimestamp": self.young_ts,
             "peerings": [{"name": "young-to-default", "network": NETWORK_URL + "default"},
                          {"name": "young-to-mtu", "network": NETWORK_URL + "mtu-a"}]},
            # A peer given as a partial URL is the same network.
            {"name": "shared-vpc", "creationTimestamp": self.old_ts,
             "peerings": [{"name": "shared-to-mtu", "network": "projects/p/global/networks/mtu-a"}]},
        ]}
        commands_run = []
        res = sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [
            ["gcloud", "compute", "networks", "peerings", "delete", "default-to-mtu", "--network=default", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "peerings", "delete", "mtu-to-default", "--network=mtu-a", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "peerings", "delete", "young-to-mtu", "--network=mtu-young", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "peerings", "delete", "shared-to-mtu", "--network=shared-vpc", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "delete", "mtu-a", "--project=p", "--quiet"],
        ])
        self.assertEqual(
            (res["peerings"], res["networks"]),
            (["default-to-mtu", "mtu-to-default", "young-to-mtu", "shared-to-mtu"], ["mtu-a"]))

    def test_a_peering_entry_of_another_shape_is_skipped(self):
        # Not a list, not an object, a name that is missing, empty or no string, on a peering or on
        # the network itself: none is a peering to delete, none stops the sweep, and the
        # well-formed entry after them still goes.
        towards_swept = {"network": NETWORK_URL + "mtu-a"}
        listed = {"networks": [
            {"name": "default", "creationTimestamp": self.old_ts, "peerings": 5},
            {"creationTimestamp": self.old_ts, "peerings": [{"name": "nameless-to-mtu", **towards_swept}]},
            {"name": "", "creationTimestamp": self.old_ts, "peerings": [{"name": "empty-to-mtu", **towards_swept}]},
            {"name": ["odd"], "creationTimestamp": self.old_ts,
             "peerings": [{"name": "odd-to-mtu", **towards_swept}]},
            {"name": "shared-vpc", "creationTimestamp": self.old_ts, "peerings": [
                "mtu-a", {"name": 7, **towards_swept}, {"name": "", **towards_swept}, dict(towards_swept),
                {"name": "shared-to-mtu", **towards_swept}]},
            {"name": "mtu-a", "description": PLANT, "creationTimestamp": self.old_ts},
        ]}
        commands_run = []
        res = sweep.sweep_project("p", runner=self.runner_for(listed, commands_run), now=self.now)
        self.assertEqual([cmd for cmd in commands_run if "delete" in cmd], [
            ["gcloud", "compute", "networks", "peerings", "delete", "shared-to-mtu", "--network=shared-vpc", "--project=p", "--quiet"],
            ["gcloud", "compute", "networks", "delete", "mtu-a", "--project=p", "--quiet"]])
        self.assertEqual((res["peerings"], res["networks"]), (["shared-to-mtu"], ["mtu-a"]))

    def test_a_security_policy_marked_by_the_label_alone_is_a_plant(self):
        # The kind takes labels (bench/README.md rule 8), so the label marks it as the description does.
        listed = {"security-policies": [
            {"name": "armor-labelled", "labels": LABELS, "creationTimestamp": self.old_ts},
            {"name": "armor-unmarked", "creationTimestamp": self.old_ts}]}
        res = sweep.sweep_project("p", runner=self.runner_for(listed, []), now=self.now)
        self.assertEqual(res["security_policies"], ["armor-labelled"])


class StackKindsAreSweptOrNamedTest(unittest.TestCase):
    """Every Google resource kind a stack under bench/tf/prebuilt or a module under
    bench/tf/modules declares is one the sweep deletes, or is named here with why a leftover is
    accepted. Not read: a plant a case makes with its own commands, a module fetched from
    another repository, the standing fleet, and the sized fleet (bench/tf/sized-fleet), which
    hack/sized_fleet.py builds in the scale project and sweeps itself. Not checked: that a
    declared object carries the plant mark (bench/README.md rule 8); a kind is accounted for
    by its type."""

    # Terraform resource type -> the kind the sweep deletes it as.
    SWEPT = {
        "google_container_cluster": "clusters",
        "google_compute_instance": "instances",
        "google_compute_forwarding_rule": "forwarding_rules",
        "google_compute_global_forwarding_rule": "forwarding_rules",
        "google_compute_service_attachment": "service_attachments",
        "google_compute_backend_service": "backend_services",
        "google_compute_region_backend_service": "backend_services",
        "google_compute_security_policy": "security_policies",
        "google_compute_region_security_policy": "security_policies",
        "google_compute_health_check": "health_checks",
        "google_compute_region_health_check": "health_checks",
        "google_compute_router": "routers",
        "google_compute_router_nat": "routers",
        "google_compute_address": "addresses",
        "google_compute_global_address": "addresses",
        "google_compute_subnetwork": "subnets",
        "google_compute_network_peering": "peerings",
        "google_compute_network": "networks",
        "google_monitoring_alert_policy": "alert_policies",
    }
    # Declared and not swept, wherever it is declared: a service account and a project IAM
    # binding (a cluster's node account and its bindings, and the cluster module's optional
    # binding for the agent's account; the sweeper role cannot touch IAM), and a node pool,
    # which goes with its cluster.
    NOT_SWEPT = {"google_service_account", "google_project_iam_member", "google_container_node_pool"}
    # Declared and not swept, accepted in the named file only: the cluster module's IAP rule
    # sits on the default network. A firewall rule on a plant network would hold that network.
    NOT_SWEPT_ONLY_IN = {"google_compute_firewall": {"bench/tf/modules/cluster/gke/main.tf"}}
    STACK_ROOTS = ("bench/tf/prebuilt", "bench/tf/modules")

    def declared(self):
        """Each (resource type, file) a per-run stack or its module declares."""
        found = set()
        for root in self.STACK_ROOTS:
            for path in sorted((_REPO_ROOT / root).rglob("*.tf")):
                if ".terraform" in path.parts:
                    continue
                text = path.read_text(encoding="utf-8")
                for kind in re.findall(r'(?m)^\s*resource\s+"(google_[a-z0-9_]+)"', text):
                    found.add((kind, path.relative_to(_REPO_ROOT).as_posix()))
        return found

    def unaccounted(self, declared):
        return sorted(
            (kind, path) for kind, path in declared
            if kind not in self.SWEPT and kind not in self.NOT_SWEPT
            and path not in self.NOT_SWEPT_ONLY_IN.get(kind, ()))

    def test_every_kind_a_stack_declares_is_swept_or_named(self):
        declared = self.declared()
        # The scan reads both roots: the stack that plants a network, and the cluster module.
        self.assertIn(("google_compute_network", "bench/tf/prebuilt/subnet-range-exhaustion/main.tf"), declared)
        self.assertIn(("google_container_cluster", "bench/tf/modules/cluster/gke/main.tf"), declared)
        self.assertEqual(
            self.unaccounted(declared), [],
            "a stack declares a kind the sweep neither deletes nor names: add the kind to the sweep "
            "and to its role (the role update goes first, docs/ci-pool-projects.md section 5.7), or "
            "name it here with why a leftover is accepted")

    def test_a_firewall_rule_outside_the_cluster_module_is_not_accounted_for(self):
        planted = {("google_compute_firewall", "bench/tf/prebuilt/nat-egress/main.tf"),
                   ("google_compute_route", "bench/tf/prebuilt/nat-egress/main.tf"),
                   ("google_compute_firewall", "bench/tf/modules/cluster/gke/main.tf"),
                   ("google_compute_router", "bench/tf/prebuilt/nat-egress/main.tf")}
        self.assertEqual(self.unaccounted(planted), [
            ("google_compute_firewall", "bench/tf/prebuilt/nat-egress/main.tf"),
            ("google_compute_route", "bench/tf/prebuilt/nat-egress/main.tf")])

    def test_the_accepted_firewall_rule_is_alone_in_its_file_and_on_the_default_network(self):
        for path in self.NOT_SWEPT_ONLY_IN["google_compute_firewall"]:
            text = (_REPO_ROOT / path).read_text(encoding="utf-8")
            # Every declaration of the kind in the file, indented or not, is the one block read.
            self.assertEqual(len(re.findall(r'(?m)^\s*resource\s+"google_compute_firewall"', text)), 1, path)
            rules = re.findall(r'(?ms)^resource\s+"google_compute_firewall".*?^\}', text)
            self.assertEqual(len(rules), 1, path)
            self.assertRegex(rules[0], r'(?m)^\s*network\s*=\s*"default"\s*(#.*)?$', path)

    def test_the_table_names_every_kind_the_sweep_reports_and_no_other(self):
        self.assertEqual(set(self.SWEPT.values()), set(sweep.empty_kinds()))
        self.assertFalse(set(self.SWEPT) & (self.NOT_SWEPT | set(self.NOT_SWEPT_ONLY_IN)))


class SweepPoolTest(unittest.TestCase):
    def test_sweep_pool_walks_boskos_and_cleans(self):
        visited = []

        def fake_walk(server, owner, state, limit, visit_callback, heartbeat=True, release_failures=None):
            self.assertEqual(state, "cleaning")
            self.assertEqual(owner, "test-owner")
            self.assertTrue(heartbeat)
            visit_callback("proj-1")
            visit_callback("proj-unmapped")

        def fake_sweep_project(name, max_age_hours=4.0, dry_run=False, runner=None, now=None):
            visited.append(name)
            return {"addresses": ["addr-1"], "subnets": [], "networks": ["net-1"]}

        with (
            mock.patch.object(sweep.boskos_pool, "walk", side_effect=fake_walk),
            mock.patch.object(sweep, "boskos_reset_stranded") as mock_reset,
            mock.patch.object(sweep, "sweep_project", side_effect=fake_sweep_project),
        ):
            report = {}
            deleted, failures, unmapped = sweep.sweep_pool(
                "http://fake-boskos",
                "test-owner",
                4.0,
                {"proj-1"},
                report=report,
            )
            mock_reset.assert_called_once_with("http://fake-boskos")
            self.assertEqual(visited, ["proj-1"])
            self.assertEqual(unmapped, ["proj-unmapped"])
            self.assertIn("proj-1", deleted)
            self.assertEqual(deleted["proj-1"]["addresses"], 1)
            self.assertEqual(deleted["proj-1"]["networks"], 1)

    def test_boskos_reset_stranded_uses_sweep_label(self):
        with mock.patch.object(sweep.boskos_pool, "reset_stranded", return_value=["p1"]) as mock_reset:
            names = sweep.boskos_reset_stranded("http://fake-boskos")
            self.assertEqual(names, ["p1"])
            mock_reset.assert_called_once_with(
                "http://fake-boskos",
                sweep.BOSKOS_SWEEP_STATE,
                sweep.BOSKOS_STRANDED_AFTER,
                "sweep",
            )

    def test_sweep_pool_partial_failure_retains_deleted_in_report(self):
        def fake_walk(server, owner, state, limit, visit_callback, heartbeat=True, release_failures=None):
            visit_callback("proj-1")

        def fake_sweep_project(name, max_age_hours=4.0, dry_run=False, runner=None, now=None):
            raise sweep.SweepError(
                "proj-1: networks: net-1 (inUse)",
                deleted={"addresses": ["addr-1"], "subnets": [], "networks": []},
            )

        with (
            mock.patch.object(sweep.boskos_pool, "walk", side_effect=fake_walk),
            mock.patch.object(sweep, "boskos_reset_stranded"),
            mock.patch.object(sweep, "sweep_project", side_effect=fake_sweep_project),
        ):
            report = {}
            deleted, failures, unmapped = sweep.sweep_pool(
                "http://fake-boskos",
                "test-owner",
                4.0,
                {"proj-1"},
                report=report,
            )
            self.assertIn("proj-1", deleted)
            self.assertEqual(deleted["proj-1"]["addresses"], 1)
            self.assertEqual(deleted["proj-1"]["subnets"], 0)
            self.assertEqual(deleted["proj-1"]["networks"], 0)
            self.assertIn("proj-1", failures)
            self.assertIn("net-1 (inUse)", failures["proj-1"])

    def test_sweep_pool_termination_records_ended_early_and_re_raises(self):
        def fake_walk(server, owner, state, limit, visit_callback, heartbeat=True, release_failures=None):
            visit_callback("proj-1")

        def fake_sweep_project(name, max_age_hours=4.0, dry_run=False, runner=None, now=None):
            raise sweep.Terminated("signal 15")

        with (
            mock.patch.object(sweep.boskos_pool, "walk", side_effect=fake_walk),
            mock.patch.object(sweep, "boskos_reset_stranded"),
            mock.patch.object(sweep, "sweep_project", side_effect=fake_sweep_project),
        ):
            report = {}
            with self.assertRaises(sweep.Terminated):
                sweep.sweep_pool(
                    "http://fake-boskos",
                    "test-owner",
                    4.0,
                    {"proj-1"},
                    report=report,
                )
            self.assertEqual(report.get("ended_early"), "signal 15")
            self.assertEqual(report.get("failures", {}).get("proj-1"), "signal 15")

    def test_sweep_pool_termination_retains_partial_deletions_in_report(self):
        def fake_walk(server, owner, state, limit, visit_callback, heartbeat=True, release_failures=None):
            visit_callback("proj-1")

        def fake_sweep_project(name, max_age_hours=4.0, dry_run=False, runner=None, now=None):
            term = sweep.Terminated("signal 15")
            setattr(term, "deleted", {"addresses": ["addr-1"], "subnets": [], "networks": []})
            raise term

        with (
            mock.patch.object(sweep.boskos_pool, "walk", side_effect=fake_walk),
            mock.patch.object(sweep, "boskos_reset_stranded"),
            mock.patch.object(sweep, "sweep_project", side_effect=fake_sweep_project),
        ):
            report = {}
            with self.assertRaises(sweep.Terminated):
                sweep.sweep_pool(
                    "http://fake-boskos",
                    "test-owner",
                    4.0,
                    {"proj-1"},
                    report=report,
                )
            self.assertEqual(report.get("ended_early"), "signal 15")
            self.assertEqual(report.get("deleted", {}).get("proj-1", {}).get("addresses"), 1)
            self.assertEqual(report.get("failures", {}).get("proj-1"), "signal 15")

    def test_sweep_pool_release_failure_joins_with_sweep_failure_without_prefix_doubling(self):
        def fake_walk(server, owner, state, limit, visit_callback, heartbeat=True, release_failures=None):
            visit_callback("proj-1")
            if release_failures is not None:
                before = release_failures.get("proj-1")
                release_failures["proj-1"] = ("%s; " % before if before else "") + "release failed: HTTP 500"

        def fake_sweep_project(name, max_age_hours=4.0, dry_run=False, runner=None, now=None):
            raise sweep.SweepError(
                "proj-1: networks: net-1 (inUse)",
                deleted={"addresses": ["addr-1"], "subnets": [], "networks": []},
            )

        with (
            mock.patch.object(sweep.boskos_pool, "walk", side_effect=fake_walk),
            mock.patch.object(sweep, "boskos_reset_stranded"),
            mock.patch.object(sweep, "sweep_project", side_effect=fake_sweep_project),
        ):
            report = {}
            deleted, failures, unmapped = sweep.sweep_pool(
                "http://fake-boskos",
                "test-owner",
                4.0,
                {"proj-1"},
                report=report,
            )
            self.assertIn("proj-1", failures)
            self.assertEqual(
                failures["proj-1"],
                "proj-1: networks: net-1 (inUse); release failed: HTTP 500",
            )
            self.assertNotIn("release failed: release failed:", failures["proj-1"])


class WriteReportTest(unittest.TestCase):
    def test_report_structure(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            args = mock.Mock(project="p1", dry_run=False, max_age_hours=4.0)
            run = {
                "deleted": {"p1": {"addresses": 3, "subnets": 1, "networks": 1}},
                "failures": {},
                "unmapped": [],
                "skipped": [],
                "ended_early": None,
            }
            sweep.write_report(report_path, args, run, 0, None, 1000.0)

            data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], 1)
            self.assertEqual(data["mode"], "project")
            self.assertFalse(data["dry_run"])
            self.assertEqual(data["max_age_hours"], 4.0)
            self.assertEqual(data["exit"], "ok")
            self.assertEqual(data["exit_code"], 0)
            self.assertIsNone(data["error"])
            self.assertIsNone(data["ended_early"])
            self.assertEqual(data["deleted"]["p1"]["addresses"], 3)
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)


class MainCliTest(unittest.TestCase):
    def setUp(self):
        super().setUp()
        # No --report and no ARTIFACTS from the shell: a main() run here writes no file.
        env = {k: v for k, v in sweep.os.environ.items() if k != sweep.ARTIFACTS_ENV}
        env_patch = mock.patch.dict(sweep.os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self._orig_signals = {
            sig: sweep.signal.getsignal(sig)
            for sig in sweep.boskos_pool.TERMINATION_SIGNALS
        }
        # Default Boskos mocks so CLI tests don't make network requests
        patch_acquire = mock.patch.object(
            sweep.boskos_pool, "acquire", side_effect=lambda server, owner, state, name=None: name or "proj-1"
        )
        patch_acquire.start()
        self.addCleanup(patch_acquire.stop)
        patch_release = mock.patch.object(sweep.boskos_pool, "release_settled")
        patch_release.start()
        self.addCleanup(patch_release.stop)
        patch_reset = mock.patch.object(sweep, "boskos_reset_stranded")
        patch_reset.start()
        self.addCleanup(patch_reset.stop)
        patch_pool = mock.patch.object(sweep, "pool_projects", return_value={"proj-1"})
        patch_pool.start()
        self.addCleanup(patch_pool.stop)

    def tearDown(self):
        for sig, handler in self._orig_signals.items():
            sweep.signal.signal(sig, handler)
        super().tearDown()

    def test_main_without_report_or_artifacts_writes_no_file(self):
        """A run without --report and without ARTIFACTS writes no report file."""
        with (
            mock.patch.object(sweep, "sweep_project", return_value={"addresses": [], "subnets": [], "networks": []}),
            mock.patch.object(sweep, "write_report") as mock_write,
        ):
            code = sweep.main(["--project", "proj-1"])
            self.assertEqual(code, 0)
            mock_write.assert_called_once_with(None, mock.ANY, mock.ANY, 0, None, mock.ANY)

    def test_signals_installed(self):
        with (
            mock.patch.object(sweep.signal, "signal") as mock_signal,
            mock.patch.object(sweep, "sweep_project", return_value={"addresses": [], "subnets": [], "networks": []}),
        ):
            sweep.main(["--project", "proj-1"])
            installed = {call.args[0]: call.args[1] for call in mock_signal.call_args_list}
            for sig in sweep.boskos_pool.TERMINATION_SIGNALS:
                self.assertIs(installed.get(sig), sweep.boskos_pool.terminate)

    def test_pool_walk_termination_releases_held_project_and_exits_143(self):
        """Proves that a termination during pool walk releases the held project and exits 143."""
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            with (
                mock.patch.object(sweep, "pool_projects", return_value={"proj-1"}),
                mock.patch.object(sweep, "boskos_reset_stranded"),
                mock.patch.object(sweep.boskos_pool, "acquire", return_value="proj-1"),
                mock.patch.object(sweep.boskos_pool, "release_settled") as mock_release_settled,
                mock.patch.object(sweep, "sweep_project", side_effect=sweep.Terminated("signal 15")),
            ):
                code = sweep.main(["--pool", "--report", report_path])
                self.assertEqual(code, sweep.TERMINATED_EXIT_CODE)
                mock_release_settled.assert_called_once()
                self.assertEqual(mock_release_settled.call_args[0][2], "proj-1")
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "terminated")
                self.assertEqual(data["exit_code"], sweep.TERMINATED_EXIT_CODE)
                self.assertEqual(data["ended_early"], "signal 15")
                self.assertEqual(data["failures"]["proj-1"], "signal 15")
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_boskos_env_defaults(self):
        env = {"BOSKOS_SERVER": "http://env-boskos:8888", "BOSKOS_OWNER": "env-owner-user"}
        with (
            mock.patch.dict(sweep.os.environ, env),
            mock.patch.object(sweep, "pool_projects", return_value={"p1"}),
            mock.patch.object(sweep, "sweep_pool", return_value=({}, {}, [])) as mock_pool,
        ):
            sweep.main(["--pool"])
            mock_pool.assert_called_once()
            args = mock_pool.call_args.args
            self.assertEqual(args[0], "http://env-boskos:8888")
            self.assertEqual(args[1], "env-owner-user")

    def test_termination_returns_143_and_writes_report(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            with (
                mock.patch.object(sweep, "pool_projects", return_value={"p1"}),
                mock.patch.object(sweep, "sweep_pool", side_effect=sweep.Terminated("signal 15")),
            ):
                code = sweep.main(["--pool", "--report", report_path])
                self.assertEqual(code, sweep.TERMINATED_EXIT_CODE)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "terminated")
                self.assertEqual(data["exit_code"], sweep.TERMINATED_EXIT_CODE)
                self.assertIn("signal 15", data["error"])
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_partial_failure_records_deleted_in_report(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            err = sweep.SweepError(
                "proj-1: networks: net-1 (inUse)",
                deleted={"addresses": ["addr-1"], "subnets": [], "networks": []},
            )
            with mock.patch.object(sweep, "sweep_project", side_effect=err):
                code = sweep.main(["--project", "proj-1", "--report", report_path])
                self.assertEqual(code, 1)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "failed")
                self.assertEqual(data["deleted"]["proj-1"]["addresses"], 1)
                self.assertEqual(data["failures"]["proj-1"], str(err))
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_mode_termination_records_partial_deletions_in_report(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            term = sweep.Terminated("signal 15")
            setattr(term, "deleted", {"addresses": ["addr-1"], "subnets": [], "networks": []})
            with mock.patch.object(sweep, "sweep_project", side_effect=term):
                code = sweep.main(["--project", "proj-1", "--report", report_path])
                self.assertEqual(code, sweep.TERMINATED_EXIT_CODE)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "terminated")
                self.assertEqual(data["deleted"]["proj-1"]["addresses"], 1)
                self.assertEqual(data["failures"]["proj-1"], "signal 15")
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_mode_invocation(self):
        with mock.patch.object(sweep, "sweep_project", return_value={"addresses": [], "subnets": [], "networks": []}) as mock_sp:
            code = sweep.main(["--project", "proj-1", "--dry-run", "--max-age-hours", "2.5"])
            self.assertEqual(code, 0)
            mock_sp.assert_called_once_with("proj-1", max_age_hours=2.5, dry_run=True)

    def test_project_mode_unmapped_project_refuses_without_acquire_or_sweep(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            with (
                mock.patch.object(sweep, "pool_projects", return_value={"proj-1"}),
                mock.patch.object(sweep.boskos_pool, "acquire") as mock_acquire,
                mock.patch.object(sweep, "sweep_project") as mock_sp,
            ):
                code = sweep.main(["--project", "p-outside", "--report", report_path])
                self.assertEqual(code, 1)
                mock_acquire.assert_not_called()
                mock_sp.assert_not_called()
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "failed")
                self.assertEqual(
                    data["failures"]["p-outside"],
                    f"project p-outside is not mapped in {sweep.CI_DEPLOY_SCRIPT}",
                )
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_mode_not_free_in_boskos_refuses(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            with (
                mock.patch.object(sweep.boskos_pool, "acquire", return_value=None),
                mock.patch.object(sweep, "sweep_project") as mock_sp,
            ):
                code = sweep.main(["--project", "proj-1", "--report", report_path])
                self.assertEqual(code, 1)
                self.assertFalse(mock_sp.called)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "failed")
                self.assertEqual(data["failures"]["proj-1"], "project proj-1 is not free in Boskos (leased, busy, or not registered there)")
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_mode_acquires_by_name_and_releases(self):
        with (
            mock.patch.object(sweep.boskos_pool, "acquire", return_value="proj-1") as mock_acquire,
            mock.patch.object(sweep.boskos_pool, "release_settled") as mock_release,
            mock.patch.object(sweep, "sweep_project", return_value={"addresses": [], "subnets": [], "networks": []}),
        ):
            code = sweep.main(["--project", "proj-1"])
            self.assertEqual(code, 0)
            mock_acquire.assert_called_once()
            self.assertEqual(mock_acquire.call_args.kwargs.get("name"), "proj-1")
            mock_release.assert_called_once()
            self.assertEqual(mock_release.call_args.args[2], "proj-1")

    def test_project_mode_release_failure_recorded_in_report(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            err = sweep.boskos_pool.BoskosError("release rejected")
            with (
                mock.patch.object(sweep.boskos_pool, "acquire", return_value="proj-1"),
                mock.patch.object(sweep.boskos_pool, "release_settled", side_effect=err),
                mock.patch.object(sweep, "sweep_project", return_value={"addresses": [], "subnets": [], "networks": []}),
            ):
                code = sweep.main(["--project", "proj-1", "--report", report_path])
                self.assertEqual(code, 1)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "failed")
                self.assertEqual(data["failures"]["proj-1"], "release failed: release rejected")
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_mode_sweep_fault_and_release_failure_joined_without_double_prefix(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            err = sweep.boskos_pool.BoskosError("release rejected")
            sweep_err = sweep.SweepError("proj-1: networks: net-1 (inUse)")
            with (
                mock.patch.object(sweep.boskos_pool, "acquire", return_value="proj-1"),
                mock.patch.object(sweep.boskos_pool, "release_settled", side_effect=err),
                mock.patch.object(sweep, "sweep_project", side_effect=sweep_err),
            ):
                code = sweep.main(["--project", "proj-1", "--report", report_path])
                self.assertEqual(code, 1)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "failed")
                self.assertEqual(data["failures"]["proj-1"], "proj-1: networks: net-1 (inUse); release failed: release rejected")
                self.assertNotIn("release failed: release failed", data["failures"]["proj-1"])
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_mode_sweep_fault_and_release_termination_preserves_both(self):
        """Proves termination during release preserves both the sweep fault and partial deletions."""
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            sweep_err = sweep.SweepError(
                "proj-1: networks: net-1 (inUse)",
                deleted={"addresses": ["addr-1"], "subnets": [], "networks": []},
            )
            with (
                mock.patch.object(sweep.boskos_pool, "acquire", return_value="proj-1"),
                mock.patch.object(sweep.boskos_pool, "release_settled", side_effect=sweep.Terminated("signal 15")),
                mock.patch.object(sweep, "sweep_project", side_effect=sweep_err),
            ):
                code = sweep.main(["--project", "proj-1", "--report", report_path])
                self.assertEqual(code, sweep.TERMINATED_EXIT_CODE)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "terminated")
                self.assertEqual(data["deleted"]["proj-1"]["addresses"], 1)
                self.assertEqual(data["failures"]["proj-1"], "proj-1: networks: net-1 (inUse)")
                self.assertIn("signal 15", data["error"])
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_project_mode_failure_on_returned_project_sets_exit_code_1_even_if_args_project_differs(self):
        """Proves that a failure in visit sets exit code 1 when keyed on visited_project."""
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            sweep_err = sweep.SweepError("proj-other: error sweeping")
            with (
                mock.patch.object(sweep.boskos_pool, "acquire", return_value="proj-other"),
                mock.patch.object(sweep.boskos_pool, "release_settled"),
                mock.patch.object(sweep, "sweep_project", side_effect=sweep_err),
            ):
                code = sweep.main(["--project", "proj-1", "--report", report_path])
                self.assertEqual(code, 1)
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "failed")
                self.assertEqual(data["failures"]["proj-other"], "proj-other: error sweeping")
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)

    def test_pool_mode_invocation(self):
        with (
            mock.patch.object(sweep, "pool_projects", return_value={"proj-1"}),
            mock.patch.object(sweep, "sweep_pool", return_value=({}, {}, [])) as mock_pool,
        ):
            code = sweep.main(["--pool", "--max-age-hours", "4.0"])
            self.assertEqual(code, 0)
            self.assertTrue(mock_pool.called)

    def test_parse_max_age_hours_valid(self):
        self.assertEqual(sweep.parse_max_age_hours("2.0"), 2.0)
        self.assertEqual(sweep.parse_max_age_hours("2.5"), 2.5)
        self.assertEqual(sweep.parse_max_age_hours("4.0"), 4.0)

    def test_parse_max_age_hours_rejects_sub_minimum_negatives_nan_and_inf(self):
        for val in ["0", "-1", "nan", "NaN", "inf", "Infinity", "1.9"]:
            with self.subTest(val=val):
                with self.assertRaises(sweep.argparse.ArgumentTypeError):
                    sweep.parse_max_age_hours(val)

    def test_main_rejects_invalid_max_age_hours(self):
        for val in ["0", "-1", "nan", "inf", "1.9"]:
            with self.subTest(val=val):
                with self.assertRaises(SystemExit) as ctx:
                    with mock.patch("sys.stderr", io.StringIO()):
                        sweep.main(["--project", "proj-1", "--max-age-hours", val])
                self.assertEqual(ctx.exception.code, 2)

    def test_parse_project_name(self):
        self.assertEqual(sweep.parse_project_name("my-project"), "my-project")
        self.assertEqual(sweep.parse_project_name("  trimmed-project  "), "trimmed-project")
        self.assertEqual(sweep.parse_project_name("proj-1"), "proj-1")
        for val in [
            "",
            "   ",
            "p1,p2",
            "p1",                # < 6 characters
            "my-project,",
            "-leading-hyphen",
            "trailing-hyphen-",
            "UPPERCASE-PROJ",
            "a" * 31,           # > 30 characters
        ]:
            with self.subTest(val=val):
                with self.assertRaises(sweep.argparse.ArgumentTypeError):
                    sweep.parse_project_name(val)

    def test_main_rejects_empty_project_name(self):
        for val in ["", "   "]:
            with self.subTest(val=val):
                with (
                    mock.patch.object(sweep, "pool_projects") as mock_pool_projects,
                    mock.patch.object(sweep, "sweep_pool") as mock_sweep_pool,
                    mock.patch("sys.stderr", io.StringIO()),
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        sweep.main(["--project", val])
                    self.assertEqual(ctx.exception.code, 2)
                    self.assertFalse(mock_pool_projects.called)
                    self.assertFalse(mock_sweep_pool.called)

    def test_main_fault_outside_visit_returns_1_without_traceback(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            report_path = tf.name

        try:
            err = sweep.SweepError("could not read ci-deploy.sh")
            with mock.patch.object(sweep, "pool_projects", side_effect=err):
                with mock.patch("sys.stderr", io.StringIO()) as fake_stderr:
                    code = sweep.main(["--pool", "--report", report_path])
                self.assertEqual(code, 1)
                self.assertIn("SweepError", fake_stderr.getvalue())
                data = json.loads(pathlib.Path(report_path).read_text(encoding="utf-8"))
                self.assertEqual(data["exit"], "failed")
                self.assertEqual(data["exit_code"], 1)
                self.assertIn("could not read ci-deploy.sh", data["error"])
        finally:
            pathlib.Path(report_path).unlink(missing_ok=True)


class BoskosAcquireByNameTest(unittest.TestCase):
    def test_boskos_acquire_rejects_comma_separated_name(self):
        with self.assertRaises(sweep.boskos_pool.BoskosError) as ctx:
            sweep.boskos_pool.acquire("http://fake-boskos", "owner", "cleaning", name="proj-1,proj-2")
        self.assertIn("acquire by name expects a single project name", str(ctx.exception))

    def test_boskos_acquire_mismatched_name_raises_boskos_error(self):
        with (
            mock.patch.object(sweep.boskos_pool, "_call", return_value=[{"name": "proj-other"}]),
            mock.patch.object(sweep.boskos_pool, "pause") as mock_pause,
            mock.patch.object(sweep.boskos_pool, "release") as mock_release,
        ):
            with self.assertRaises(sweep.boskos_pool.BoskosError) as ctx:
                sweep.boskos_pool.acquire("http://fake-boskos", "owner", "cleaning", name="proj-1")
            self.assertIn("acquire requested 'proj-1' but Boskos returned 'proj-other'", str(ctx.exception))
            mock_release.assert_called_once_with("http://fake-boskos", "owner", "proj-other")
            mock_pause.assert_called_once()

    def test_boskos_acquire_mismatched_name_settled_release_retries_on_401(self):
        err_401 = sweep.boskos_pool.urllib.error.HTTPError(
            "http://fake-boskos/release", 401, "Unauthorized", {}, io.BytesIO(b"owner mismatch")
        )
        with (
            mock.patch.object(sweep.boskos_pool, "_call", return_value=[{"name": "proj-other"}]),
            mock.patch.object(sweep.boskos_pool, "pause") as mock_pause,
            mock.patch.object(sweep.boskos_pool, "release", side_effect=[err_401, None]) as mock_release,
            mock.patch("sys.stderr", io.StringIO()) as mock_stderr,
        ):
            with self.assertRaises(sweep.boskos_pool.BoskosError) as ctx:
                sweep.boskos_pool.acquire("http://fake-boskos", "owner", "cleaning", name="proj-1")
            self.assertIn("acquire requested 'proj-1' but Boskos returned 'proj-other'", str(ctx.exception))
            self.assertEqual(mock_release.call_count, 2)
            self.assertEqual(mock_pause.call_count, 2)
            self.assertIn("releasing again", mock_stderr.getvalue())

    def test_boskos_acquire_mismatched_name_release_failure_logs_to_stderr_and_raises_boskos_error(self):
        with (
            mock.patch.object(sweep.boskos_pool, "_call", return_value=[{"name": "proj-other"}]),
            mock.patch.object(sweep.boskos_pool, "pause"),
            mock.patch.object(sweep.boskos_pool, "release", side_effect=sweep.boskos_pool.BoskosError("release rejected")),
            mock.patch("sys.stderr", io.StringIO()) as mock_stderr,
        ):
            with self.assertRaises(sweep.boskos_pool.BoskosError) as ctx:
                sweep.boskos_pool.acquire("http://fake-boskos", "owner", "cleaning", name="proj-1")
            self.assertIn("acquire requested 'proj-1' but Boskos returned 'proj-other'", str(ctx.exception))
            self.assertIn("proj-other: release of the unexpected resource failed (release rejected)", mock_stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
