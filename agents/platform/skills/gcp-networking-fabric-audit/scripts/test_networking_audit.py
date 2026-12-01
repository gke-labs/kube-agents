#!/usr/bin/env python3
"""Unit tests for networking_audit.py."""

import hashlib
import io
import json
import tempfile
import unittest
import subprocess
from unittest import mock
from unittest.mock import patch

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import networking_audit

# Every resolver asks the operator's answer when a run passes neither scope flag:
# the root-owned file the sandbox writes, else KUBEAGENTS_SCOPE_DECLARED. A shell
# that carries either (the sandbox session, a developer reproducing the guard)
# would turn this suite's listing tests into refusals. The suite is about the
# collector, not the host it runs on, so both are neutralised at import.
os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)  # module-level, on purpose
_fleet_scope_args = networking_audit.fleet_scope_args  # the collector's own import; one module, one path

_fleet_scope_args.SCOPE_DECLARED_FILE = "/nonexistent/kube-agents-sandbox/scope-declared"

class TestNetworkingAudit(unittest.TestCase):
    def setUp(self):
        # Project numbers are remembered for a run; each test is its own run.
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)

    def test_unreadable_project_target_is_gate_failed_not_fatal(self):
        def run(cmd, *args, **kwargs):
            return (1, "", "ERROR: PERMISSION_DENIED compute.routers.list")
        with patch("networking_audit.run_cmd", side_effect=run), patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("denied-proj")
        self.assertEqual(entry["name"], "project/denied-proj")
        self.assertEqual(entry["outcome"], "gate-failed")
        self.assertIn("PERMISSION_DENIED", entry["error"])

    def test_api_disabled_project_contributes_no_target(self):
        def run(cmd, *args, **kwargs):
            return (
                1,
                "",
                "ERROR: (gcloud.compute.routers.list) SERVICE_DISABLED: Compute Engine API has not been used in project no-compute-proj",
            )
        with patch("networking_audit.run_cmd", side_effect=run), patch("sys.stderr", new_callable=io.StringIO):
            self.assertIsNone(networking_audit.collect_project_target("no-compute-proj"))

    def _refusal_run(self, own_number):
        def fake(cmd, *args, **kwargs):
            if cmd[:3] == ["gcloud", "projects", "describe"]:
                return (0, f"{own_number}\n", "")
            return (
                1,
                "",
                "ERROR: (gcloud.compute.forwarding-rules.list) SERVICE_DISABLED: Compute Engine API "
                "has not been used in project 111111111111 before or it is disabled.",
            )
        return fake

    def test_quota_project_refusal_is_a_failed_read(self):
        """A refusal naming another project's number says nothing about this one."""
        with patch("networking_audit.run_cmd", side_effect=self._refusal_run("222222222222")), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("real-proj")
        self.assertEqual(entry["outcome"], "gate-failed")
        self.assertIn("the API is off in a project other than 'real-proj', such as a quota project", entry["error"])

        def describe_failed(cmd, *args, **kwargs):
            if cmd[:3] == ["gcloud", "projects", "describe"]:
                return (1, "", "PERMISSION_DENIED: resourcemanager.projects.get")
            return self._refusal_run("222222222222")(cmd, *args, **kwargs)

        networking_audit.PROJECT_NUMBERS.clear()  # a second run
        with patch("networking_audit.run_cmd", side_effect=describe_failed), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("real-proj")
        self.assertIn(
            "`gcloud projects describe real-proj` failed (rc=1), so the refusal's project number could not be compared",
            entry["error"],
        )

    def test_project_number_is_described_once_per_run(self):
        calls = []

        def run(cmd, *args, **kwargs):
            calls.append(cmd)
            return self._refusal_run("111111111111")(cmd, *args, **kwargs)

        with patch("networking_audit.run_cmd", side_effect=run), patch("sys.stderr", new_callable=io.StringIO):
            for _ in range(3):
                networking_audit.run_gcloud_json(["gcloud", "compute", "instances", "list", "--project", "real-proj"])
        self.assertEqual(sum(cmd[:3] == ["gcloud", "projects", "describe"] for cmd in calls), 1)

    def test_own_numbered_refusal_is_empty(self):
        with patch("networking_audit.run_cmd", side_effect=self._refusal_run("111111111111")), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertIsNone(networking_audit.collect_project_target("real-proj"))


class Unstubbed(BaseException):
    """A call no fake modelled. A `BaseException`, so no `except Exception` in
    the collector can turn it into an ordinary gate-failed row: the test errors
    naming the command instead."""


def project_answers(**overrides):
    """JSON answers for every read the collector makes against one project, by
    the phrase that picks the read out of its argv. Every list read answers
    `[]` and `get-status` answers `{}` unless a test overrides it."""
    answers = {
        "get-nat-mapping-info": [],
        "get-status": {},
        "routers list": [],
        "subnets list": [],
        "clusters list": [],
        "instances list": [],
        "addresses list": [],
        "forwarding-rules list": [],
        "networks list": [],
        "security-policies list": [],
        "backend-services list": [],
        "firewall-rules list": [],
    }
    answers.update(overrides)
    return answers


class Warned:
    """A `project_answers` answer for a read that exits 0 and writes `stderr`,
    as a gcloud list does when some regions or zones did not respond."""

    def __init__(self, answer, stderr):
        self.answer = answer
        self.stderr = stderr


def fake_run_cmd(per_project, calls=None):
    """A `run_cmd` answering each project's reads from `project_answers`. An
    answer that is a `(rc, stderr)` tuple is a failed read; a `Warned` answer
    is a read that passed and wrote its `stderr` too."""

    def run(cmd, *args, **kwargs):
        if calls is not None:
            calls.append(list(cmd))
        joined = " ".join(cmd)
        answers = per_project.get(networking_audit.project_flag_value(cmd) or "", {})
        for phrase, answer in answers.items():
            if phrase in joined:
                if isinstance(answer, Warned):
                    return (0, json.dumps(answer.answer), answer.stderr)
                if isinstance(answer, tuple):
                    return (answer[0], "", answer[1])
                return (0, json.dumps(answer), "")
        raise Unstubbed(f"unstubbed command: {joined}")

    return run


class MainSweepTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)

    def manifest(self, projects, per_project, *extra):
        output = os.path.join(self.tmpdir, "manifest.json")
        with patch.object(networking_audit, "get_target_projects", return_value=projects), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("sys.stderr", new_callable=io.StringIO):
            rc = networking_audit.main(["--output", output, *extra])
        with open(output, encoding="utf-8") as f:
            return rc, json.load(f)

    def test_one_denied_project_does_not_abort_the_rest(self):
        """The whole point of the sweep: a 403 on one project still audits the others."""
        rejected_rule = [{
            "name": "psc-ep-1",
            "region": "projects/readable/regions/us-central1",
            "target": "projects/readable/regions/us-central1/serviceAttachments/sa-1",
            "pscConnectionStatus": "REJECTED",
        }]
        denied = {phrase: (1, "PERMISSION_DENIED") for phrase in project_answers()}
        rc, manifest = self.manifest(
            ["denied", "readable"],
            {"denied": denied, "readable": project_answers(**{"forwarding-rules list": rejected_rule})},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(manifest["audit"], "gcp-networking-fabric-audit")
        by_name = {entry["name"]: entry for entry in manifest["clusters"]}
        self.assertEqual(by_name["project/denied"]["outcome"], "gate-failed")
        self.assertEqual(by_name["denied/UNENUMERATED_SUBNETS"]["outcome"], "gate-failed")
        readable = by_name["project/readable"]
        self.assertEqual(readable["outcome"], "collected")
        self.assertEqual([c["object"] for c in readable["candidates"]], ["ForwardingRule/us-central1/psc-ep-1"])

    def test_no_projects_resolved_records_unknown_and_exits_non_zero(self):
        rc, manifest = self.manifest([], {})
        self.assertEqual(rc, 1)
        self.assertEqual([entry["name"] for entry in manifest["clusters"]], ["project/unknown"])
        self.assertIn("no target could be read", manifest["error"])

    def test_failed_projects_list_is_one_unenumerated_row_with_its_tail(self):
        """A listing failure must make the run partial, not read as the whole fleet."""
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "",
            "GCP_PROJECT_ID": "p-host",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }
        answers = fake_run_cmd({"p-host": project_answers()})

        def run(cmd, *args, **kwargs):
            if "projects" in cmd and "list" in cmd:
                return (1, "", "ERROR: cloudresourcemanager.googleapis.com is not reachable " + "x" * 400)
            if "config" in cmd:
                return (0, "", "")
            return answers(cmd)

        output = os.path.join(self.tmpdir, "narrowed.json")
        with patch.dict(os.environ, env, clear=False), \
                patch.object(networking_audit, "run_cmd", side_effect=run), \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("sys.stderr", new_callable=io.StringIO):
            networking_audit.main(["--output", output])
        with open(output, encoding="utf-8") as f:
            manifest = json.load(f)
        rows = [e for e in manifest["clusters"] if e["name"] == "project/UNENUMERATED_PROJECTS"]
        self.assertEqual(len(rows), 1)
        self.assertIn("gcloud projects list", rows[0]["error"])
        self.assertTrue(rows[0]["error"].endswith(networking_audit.UNENUMERATED_TAIL))
        self.assertLessEqual(len(rows[0]["error"]), networking_audit.ERROR_EXCERPT_CHARS)
        self.assertIn("project/p-host", [e["name"] for e in manifest["clusters"]])

    def test_killed_run_leaves_no_stale_manifest(self):
        out = os.path.join(self.tmpdir, "manifest.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"audit": "gcp-networking-fabric-audit", "clusters": ["yesterday"]}, f)
        with patch.object(networking_audit, "get_target_projects", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                networking_audit.main(["--output", out])
        self.assertFalse(os.path.exists(out))

    def test_without_output_the_manifest_goes_to_stdout(self):
        stdout = io.StringIO()
        with patch.object(networking_audit, "get_target_projects", return_value=["p1"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": project_answers()})), \
                patch("sys.stdout", stdout), patch("sys.stderr", new_callable=io.StringIO):
            rc = networking_audit.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout.getvalue())["audit"], "gcp-networking-fabric-audit")


class ProjectResolutionTest(unittest.TestCase):
    def test_cli_project_wins(self):
        with patch.dict(os.environ, {networking_audit.MONITORED_PROJECTS_ENV: "x,y"}):
            self.assertEqual(networking_audit.get_target_projects("cli-proj"), ["cli-proj"])

    def test_env_projects_merge(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "m1, m2 m3",
            "GCP_PROJECT_ID": "g1",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(
                networking_audit.get_target_projects(None),
                ["g1", "m1", "m2", "m3"],
            )

    def test_gcloud_default_when_nothing_set(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "",
            "GCP_PROJECT_ID": "",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
            networking_audit, "run_cmd", return_value=(0, "from-gcloud\n", "")
        ):
            self.assertEqual(networking_audit.get_target_projects(None), ["from-gcloud"])

    def test_projects_list_discovered_when_monitored_not_set(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "",
            "GCP_PROJECT_ID": "p-host",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }

        def fake_run(cmd, **kwargs):
            if "projects" in cmd and "list" in cmd:
                return (0, "p-host\np-extra\n", "")
            return (0, "", "")

        with patch.dict(os.environ, env, clear=False), patch.object(
            networking_audit, "run_cmd", side_effect=fake_run
        ):
            self.assertEqual(
                networking_audit.get_target_projects(None),
                ["p-extra", "p-host"],
            )

    def test_listing_that_omits_the_host_project_is_reported_as_filtered(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "",
            "GCP_PROJECT_ID": "p-host",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }

        def fake_run(cmd, **kwargs):
            if "projects" in cmd and "list" in cmd:
                return (0, "p-extra\n", "")
            return (0, "", "")

        errors: list[str] = []
        with patch.dict(os.environ, env, clear=False), patch.object(
            networking_audit, "run_cmd", side_effect=fake_run
        ):
            projects = networking_audit.get_target_projects(None, errors)
        self.assertEqual(projects, ["p-extra", "p-host"])
        self.assertEqual(len(errors), 1)
        self.assertIn("did not name p-host", errors[0])

    def test_blank_monitored_projects_runs_discovery(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: " , ",
            "GCP_PROJECT_ID": "p-host",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }

        def fake_run(cmd, **kwargs):
            if "projects" in cmd and "list" in cmd:
                return (0, "p-host\np-extra\n", "")
            return (0, "", "")

        errors: list[str] = []
        with patch.dict(os.environ, env, clear=False), patch.object(
            networking_audit, "run_cmd", side_effect=fake_run
        ):
            self.assertEqual(networking_audit.get_target_projects(None, errors), ["p-extra", "p-host"])
        self.assertEqual(errors, [])

    def test_config_project_is_unioned_even_when_env_names_one(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "",
            "GCP_PROJECT_ID": "p-env",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }

        def fake_run(cmd, **kwargs):
            if "projects" in cmd and "list" in cmd:
                return (0, "p-env\np-config\n", "")
            if "config" in cmd:
                return (0, "p-config\n", "")
            return (0, "", "")

        errors: list[str] = []
        with patch.dict(os.environ, env, clear=False), patch.object(
            networking_audit, "run_cmd", side_effect=fake_run
        ) as run:
            self.assertEqual(networking_audit.get_target_projects(None, errors), ["p-config", "p-env"])
        self.assertIn(list(networking_audit.CONFIG_PROJECT_CMD), [c.args[0] for c in run.call_args_list])
        self.assertEqual(errors, [])

    def test_narrowed_runs_are_reported_so_other_projects_are_not_resolved(self):
        with patch.dict(os.environ, {networking_audit.MONITORED_PROJECTS_ENV: ""}):
            errors: list[str] = []
            self.assertEqual(networking_audit.get_target_projects("cli-proj", errors), ["cli-proj"])
            self.assertEqual(len(errors), 1)
            self.assertIn("--project-id", errors[0])
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "m1,m2",
            "GCP_PROJECT_ID": "",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(networking_audit, "run_cmd") as run:
            errors = []
            self.assertEqual(networking_audit.get_target_projects(None, errors), ["m1", "m2"])
            run.assert_not_called()
        self.assertEqual(len(errors), 1)
        self.assertIn(networking_audit.MONITORED_PROJECTS_ENV, errors[0])

        with tempfile.TemporaryDirectory() as tmpdir:
            out = os.path.join(tmpdir, "manifest.json")
            with patch.object(networking_audit, "run_cmd", return_value=(0, "", "")), \
                    patch("sys.stdout", new_callable=io.StringIO), \
                    patch("sys.stderr", new_callable=io.StringIO):
                networking_audit.main(["--project-id", "cli-proj", "--output", out])
            with open(out, encoding="utf-8") as f:
                manifest = json.load(f)
        self.assertIn("project/UNENUMERATED_PROJECTS", [t["name"] for t in manifest["clusters"]])

    def test_numeric_project_id_is_normalised_before_comparing_with_listing(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "",
            "GCP_PROJECT_ID": "123456789012",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["gcloud", "projects", "describe"]:
                return (0, "p-host\n", "")
            if "projects" in cmd and "list" in cmd:
                return (0, "p-host\np-extra\n", "")
            return (0, "", "")

        errors: list[str] = []
        with patch.dict(os.environ, env, clear=False), patch.object(
            networking_audit, "run_cmd", side_effect=fake_run
        ):
            self.assertEqual(networking_audit.get_target_projects(None, errors), ["p-extra", "p-host"])
        self.assertEqual(errors, [])

    def test_numeric_project_id_describe_failure_records_error_without_double_auditing(self):
        env = {
            networking_audit.MONITORED_PROJECTS_ENV: "",
            "GCP_PROJECT_ID": "123456789012",
            "GKE_PROJECT_ID": "",
            "PROJECT_ID": "",
        }

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["gcloud", "projects", "describe"]:
                return (1, "", "PERMISSION_DENIED: resourcemanager.projects.get denied")
            if "config" in cmd:
                return (0, "p-host\n", "")
            if "projects" in cmd and "list" in cmd:
                return (0, "p-host\np-extra\n", "")
            return (0, "", "")

        errors: list[str] = []
        with patch.dict(os.environ, env, clear=False), patch.object(
            networking_audit, "run_cmd", side_effect=fake_run
        ):
            self.assertEqual(networking_audit.get_target_projects(None, errors), ["p-extra", "p-host"])
        self.assertEqual(len(errors), 1)
        self.assertIn("gcloud projects describe 123456789012", errors[0])
        self.assertIn("PERMISSION_DENIED", errors[0])
        self.assertNotIn("listing is filtered", errors[0])


FLEET_AUDIT_SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "fleet-audit", "scripts")
PLATFORM_SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "scripts")
SUBNET_LINK = "https://www.googleapis.com/compute/v1/projects/p1/regions/us-central1/subnetworks/{}"
HOST_LINK = "https://www.googleapis.com/compute/v1/projects/host/regions/us-central1/subnetworks/{}"


def subnet(name, cidr, secondary=(), purpose="PRIVATE", project="p1"):
    return {
        "name": name,
        "region": f"https://www.googleapis.com/compute/v1/projects/{project}/regions/us-central1",
        "ipCidrRange": cidr,
        "secondaryIpRanges": [{"rangeName": r, "ipCidrRange": c} for r, c in secondary],
        "purpose": purpose,
        "selfLink": f"https://www.googleapis.com/compute/v1/projects/{project}/regions/us-central1/subnetworks/{name}",
    }


def gke_cluster(name, subnet_name, default_range, default_util, pools=(), subnet_project="p1"):
    return {
        "name": name,
        "location": "us-central1-a",
        "subnetwork": subnet_name,
        "ipAllocationPolicy": {
            "clusterSecondaryRangeName": default_range,
            "defaultPodIpv4RangeUtilization": default_util,
        },
        "nodePools": [
            {
                "name": pool,
                "podIpv4CidrSize": prefix,
                "networkConfig": {
                    "podRange": pod_range,
                    "podIpv4RangeUtilization": util,
                    "subnetwork": f"projects/{subnet_project}/regions/us-central1/subnetworks/{subnet_name}",
                },
            }
            for pool, pod_range, util, prefix in pools
        ],
    }


def reads(**results):
    """A run_gcloud_json fake answering each of the subnet sweep's reads by role."""
    roles = (
        ("subnets", "subnets"), ("clusters", "clusters"), ("instances", "instances"),
        ("addresses", "addresses"), ("forwarding-rules", "forwarding_rules"),
    )

    def fake(cmd, warnings=None):
        for word, role in roles:
            if word in cmd:
                result = results.get(role, [])
                return result if isinstance(result, tuple) else (result, None)
        raise AssertionError(f"unexpected command {cmd}")
    return fake


def fleet_reads(per_project):
    """A run_gcloud_json fake answering each project's reads from its own `reads` results."""
    fakes = {project: reads(**results) for project, results in per_project.items()}

    def fake(cmd, warnings=None):
        return fakes[networking_audit.project_flag_value(cmd)](cmd)
    return fake


def subnet_sweep(projects, fake):
    """Both subnet passes over `projects`, as main runs them."""
    skipped, active = [], []
    stderr = io.StringIO()
    with patch.object(networking_audit, "run_gcloud_json", side_effect=fake), patch("sys.stderr", stderr):
        usage = networking_audit.read_subnet_usage(projects)
        findings = networking_audit.audit_subnet_capacity(projects, usage, skipped, active)
    return findings, skipped, active, stderr.getvalue()


class SubnetCapacityTest(unittest.TestCase):
    def sweep(self, **results):
        return subnet_sweep(["p1"], reads(**results))

    def test_pod_range_at_90_percent_is_flagged_and_80_percent_is_not(self):
        findings, skipped, active, _ = self.sweep(
            subnets=[subnet("gke", "10.0.0.0/20", [("pods-a", "10.4.0.0/20"), ("pods-b", "10.8.0.0/20")])],
            clusters=[
                gke_cluster("c-a", "gke", "pods-a", 0.9, [("pool-a", "pods-a", 0.9, 24)]),
                gke_cluster("c-b", "gke", "pods-b", 0.8, [("pool-b", "pods-b", 0.8, 24)]),
            ],
        )
        self.assertEqual(skipped, [])
        self.assertEqual([f["object"] for f in findings], ["SecondaryRange/pods-a"])
        finding = findings[0]
        self.assertEqual(finding["check"], "subnet-ip-exhaustion")
        self.assertEqual(finding["severity"], "critical")
        self.assertEqual(finding["cluster"], "p1/us-central1/gke")
        self.assertEqual(finding["namespace"], "")
        self.assertEqual(finding["remediation"], {"kind": "manual"})
        self.assertEqual(
            finding["evidence"]["excerpt"],
            "Pod range pods-a (10.4.0.0/20): GKE reports 90.0% allocated (cluster c-a, node pool pool-a); "
            "about 1 more /24 node blocks fit",
        )
        self.assertEqual(
            finding["evidence"]["command"],
            "gcloud container clusters list --project=p1 "
            "'--format=json(name,location,network,subnetwork,networkConfig,privateClusterConfig,ipAllocationPolicy,nodePools,autopilot,addonsConfig)'",
        )
        # 1 - 0.9 is 0.0999... in floating point; it reads as the 10% the excerpt implies.
        self.assertEqual(finding["title"], "Pod range pods-a of subnet gke in us-central1 has 10% available")
        self.assertEqual([e["name"] for e in active], ["p1/us-central1/gke"])

    def test_primary_counts_unique_addresses_plus_the_reserved_four(self):
        """A reserved address bound to a VM is one address; other subnets' addresses do not count."""
        own = SUBNET_LINK.format("small")
        findings, _, active, _ = self.sweep(
            subnets=[subnet("small", "10.0.0.0/29")],
            instances=[
                {"networkInterfaces": [{"networkIP": "10.0.0.2", "subnetwork": own}]},
                {"networkInterfaces": [{"networkIP": "10.0.0.3", "subnetwork": own}]},
                # Same subnet name and region in a Shared VPC host project.
                {"networkInterfaces": [{
                    "networkIP": "10.0.0.6",
                    "subnetwork": "https://www.googleapis.com/compute/v1/projects/host/regions/us-central1/subnetworks/small",
                }]},
            ],
            addresses=[{"address": "10.0.0.2", "subnetwork": own}],
            forwarding_rules=[
                {"IPAddress": "10.0.0.5", "subnetwork": own},
                {"IPAddress": "34.1.2.3"},
            ],
        )
        self.assertEqual([f["object"] for f in findings], ["Subnet/small"])
        self.assertEqual(
            findings[0]["evidence"]["excerpt"],
            "primary range 10.0.0.0/29: at least 7 of 8 addresses in use (12% available); counted from VM "
            "NICs, internal addresses and forwarding rules, so serverless connectors and Google-managed "
            "endpoints are not included",
        )
        self.assertEqual(findings[0]["title"], "Subnet small in us-central1 has 12% of its primary range available")
        command = findings[0]["evidence"]["command"]
        for read in ("subnets list", "instances list", "addresses list", "forwarding-rules list"):
            self.assertIn(read, command)
        self.assertNotIn("clusters list", command)
        self.assertNotIn("limitations", active[0])

    def test_roomy_primary_range_is_not_flagged(self):
        findings, _, active, _ = self.sweep(subnets=[subnet("big", "10.0.0.0/24")])
        self.assertEqual(findings, [])
        self.assertEqual(len(active), 1)

    def test_proxy_only_subnet_is_skipped(self):
        findings, skipped, active, stderr = self.sweep(
            subnets=[
                subnet("proxy", "10.9.0.0/30", purpose="REGIONAL_MANAGED_PROXY"),
                subnet("plain", "10.0.0.0/24", purpose=None),
            ],
        )
        self.assertEqual(findings, [])
        self.assertEqual(skipped, [])
        self.assertEqual([e["name"] for e in active], ["p1/us-central1/plain"])
        self.assertIn("proxy (REGIONAL_MANAGED_PROXY)", stderr)

    def test_clusters_list_failure_is_a_limitation_and_primary_is_still_measured(self):
        own = SUBNET_LINK.format("small")
        findings, skipped, active, _ = self.sweep(
            subnets=[subnet("small", "10.0.0.0/29", [("pods", "10.4.0.0/20")])],
            clusters=(None, "gcloud container clusters list failed (1): PERMISSION_DENIED"),
            instances=[{"networkInterfaces": [{"networkIP": f"10.0.0.{i}", "subnetwork": own}]} for i in (2, 3, 4)],
        )
        self.assertEqual(skipped, [])
        self.assertEqual([f["object"] for f in findings], ["Subnet/small"])
        self.assertIn("Pod ranges not read", active[0]["limitations"])
        self.assertIn("PERMISSION_DENIED", active[0]["limitations"])
        self.assertEqual(active[0]["checks_run"][0]["check"], "subnet-ip-exhaustion")

    def test_failed_primary_read_is_named_in_limitations(self):
        _, _, active, _ = self.sweep(
            subnets=[subnet("big", "10.0.0.0/24")],
            addresses=(None, "gcloud compute addresses list failed (1): PERMISSION_DENIED"),
        )
        self.assertIn("internal addresses not read", active[0]["limitations"])
        self.assertNotIn("Pod ranges", active[0]["limitations"])

    def test_subnets_list_failure_skips_the_project(self):
        findings, skipped, active, _ = self.sweep(subnets=(None, "subnets list failed (1): PERMISSION_DENIED"))
        self.assertEqual((findings, active), ([], []))
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["cluster"], "p1/UNENUMERATED_SUBNETS")
        self.assertEqual(skipped[0]["project"], "p1")
        self.assertIn("PERMISSION_DENIED", skipped[0]["reason"])

    @patch("networking_audit.run_cmd")
    def test_api_disabled_project_yields_nothing(self, mock_run_cmd):
        mock_run_cmd.return_value = (
            1, "", "ERROR: SERVICE_DISABLED: Compute Engine API has not been used in project p1",
        )
        skipped, active = [], []
        usage = networking_audit.read_subnet_usage(["p1"])
        findings = networking_audit.audit_subnet_capacity(["p1"], usage, skipped, active)
        self.assertEqual((findings, skipped, active), ([], [], []))

    def test_highest_utilization_wins_for_a_shared_range(self):
        findings, _, _, _ = self.sweep(
            subnets=[subnet("gke", "10.0.0.0/20", [("shared", "10.4.0.0/20")])],
            clusters=[
                gke_cluster("c-low", "gke", "shared", 0.5, [("pool-low", "shared", 0.5, 23)]),
                gke_cluster("c-high", "gke", "shared", 0.95, [("pool-high", "shared", 0.95, 24)]),
            ],
        )
        self.assertEqual(len(findings), 1)
        # The larger /23 block is kept, so the estimate errs low: 205 free addresses hold no /23.
        self.assertEqual(
            findings[0]["evidence"]["excerpt"],
            "Pod range shared (10.4.0.0/20): GKE reports 95.0% allocated (cluster c-high, node pool pool-high); "
            "about 0 more /23 node blocks fit",
        )

    def test_cluster_default_range_region_comes_from_a_zonal_location(self):
        cluster = gke_cluster("c", "default", "pods", 0.99)
        ranges = networking_audit.pod_range_utilization([cluster], "p1")
        self.assertEqual(
            ranges,
            {("p1", "us-central1", "default", "pods"): {
                "utilization": 0.99, "prefix": None, "cluster": "c", "pool": None, "project": "p1",
                "unreadable": [],
            }},
        )
        findings, _, _, _ = self.sweep(
            subnets=[{**subnet("default", "10.128.0.0/20", [("pods", "10.4.0.0/20")]),
                      "selfLink": SUBNET_LINK.format("default")}],
            clusters=[cluster],
        )
        # No node pool, so neither the pool nor the block estimate is known.
        self.assertEqual(
            findings[0]["evidence"]["excerpt"],
            "Pod range pods (10.4.0.0/20): GKE reports 99.0% allocated (cluster c)",
        )

    def test_unreadable_utilization_is_a_limitation_not_a_clean_range(self):
        subnets = [subnet("gke", "10.0.16.0/20", [("pods", "10.4.0.0/20")])]
        for raw in (float("nan"), float("inf"), 1.5, -0.2, "nan"):
            with self.subTest(raw=raw):
                findings, _, active, _ = self.sweep(
                    subnets=subnets, clusters=[gke_cluster("c", "gke", "pods", raw)])
                self.assertEqual(findings, [])
                self.assertIn("Pod range pods: GKE reported utilization", active[0]["limitations"])
                self.assertIn("not a fraction in 0-1", active[0]["limitations"])

    def test_unreadable_report_does_not_mask_a_readable_one(self):
        cluster = gke_cluster("c", "gke", "pods", float("nan"), [("pool", "pods", 0.9, 24)])
        findings, _, active, _ = self.sweep(
            subnets=[subnet("gke", "10.0.16.0/20", [("pods", "10.4.0.0/20")])], clusters=[cluster])
        self.assertEqual([f["object"] for f in findings], ["SecondaryRange/pods"])
        self.assertIn("90.0% allocated (cluster c, node pool pool)", findings[0]["evidence"]["excerpt"])
        self.assertIn("GKE reported utilization nan (cluster c)", active[0]["limitations"])

    def test_unparsable_subnet_range_is_uncounted_not_measured(self):
        findings, _, active, stderr = self.sweep(subnets=[subnet("bad", "not-a-cidr"), subnet("ok", "10.0.0.0/24")])
        self.assertEqual([e["name"] for e in active], ["p1/us-central1/ok"])
        self.assertEqual(findings, [])
        self.assertIn("bad (unparsable range 'not-a-cidr')", stderr)

    def test_additional_pod_ranges_are_read(self):
        cluster = gke_cluster("c", "gke", "pods", 0.1, [("pool", "pods", 0.1, 24)])
        cluster["ipAllocationPolicy"]["additionalPodRangesConfig"] = {
            "podRangeInfo": [{"rangeName": "extra", "utilization": 0.9}],
        }
        ranges = networking_audit.pod_range_utilization([cluster], "p1")
        self.assertEqual(ranges[("p1", "us-central1", "gke", "extra")]["utilization"], 0.9)
        self.assertEqual(ranges[("p1", "us-central1", "gke", "pods")]["pool"], "pool")

    def test_node_blocks_that_fit(self):
        # 0.29% of a /14 is three /24 node blocks; 262144 * 0.9971 = 261384 free, 1021 whole /24s.
        self.assertEqual(networking_audit.node_blocks_that_fit("10.0.0.0/14", 0.0029, 24), 1021)
        self.assertEqual(networking_audit.node_blocks_that_fit("10.0.0.0/24", 1.0, 24), 0)
        self.assertEqual(networking_audit.node_blocks_that_fit("10.0.0.0/20", 0.5, 22), 2)
        self.assertIsNone(networking_audit.node_blocks_that_fit("10.0.0.0/20", 0.5, None))

    def test_block_prefix_outside_ipv4_is_unreadable_not_fatal(self):
        for value in (33, -1, "40"):
            with self.subTest(value=value):
                self.assertIsNone(networking_audit._prefix(value))
        self.assertEqual(networking_audit._prefix("24"), 24)
        # A pool reporting a nonsense block size drops the estimate, not the run.
        cluster = gke_cluster("c1", "gke", "pods", 0.95, [("pool", "pods", 0.95, 99)])
        ranges = networking_audit.pod_range_utilization([cluster], "p1")
        pod = ranges[("p1", "us-central1", "gke", "pods")]
        self.assertIsNone(networking_audit.node_blocks_that_fit("10.0.0.0/20", pod["utilization"], pod.get("prefix")))

    def test_scope_entry_shape(self):
        _, _, active, _ = self.sweep(subnets=[subnet("big", "10.0.0.0/24")])
        entry = active[0]
        self.assertEqual(entry["location"], "us-central1")
        self.assertEqual(entry["project"], "p1")
        # A subnet target owes `subnet-ip-exhaustion` alone (`AuditSpec.scopes`),
        # so it declares nothing inapplicable.
        self.assertNotIn("checks_not_applicable", entry)
        command = entry["checks_run"][0]["command"]
        self.assertEqual(command.count(" && "), 4)
        self.assertTrue(command.startswith("gcloud compute networks subnets list --project=p1 "))

    def test_percent_available_rounds_float_noise_before_flooring(self):
        self.assertEqual(networking_audit.percent_available(1 - 0.9), 10)
        self.assertEqual(networking_audit.percent_available(1 - 0.86), 14)
        self.assertEqual(networking_audit.percent_available(0.149), 14)

    def test_partial_clusters_listing_is_a_limitation(self):
        """gcloud exits 0 when zones time out; the clusters it did return still count."""
        clusters = [gke_cluster("c", "gke", "pods", 0.95, [("pool", "pods", 0.95, 24)])]
        warning = (
            "WARNING: The following zones did not respond: us-east1-b. List results may be incomplete.\n"
        )

        def fake_run(cmd, *args, **kwargs):
            if "subnets" in cmd:
                return (0, json.dumps([subnet("gke", "10.0.0.0/20", [("pods", "10.4.0.0/20")])]), "")
            if "clusters" in cmd:
                return (0, json.dumps(clusters), warning)
            return (0, "[]", "")

        skipped, active = [], []
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run):
            usage = networking_audit.read_subnet_usage(["p1"])
            findings = networking_audit.audit_subnet_capacity(["p1"], usage, skipped, active)
        self.assertEqual([f["object"] for f in findings], ["SecondaryRange/pods"])
        self.assertIn("Pod ranges partially read: `gcloud container clusters list --project=p1", active[0]["limitations"])
        self.assertIn("did not respond: us-east1-b", active[0]["limitations"])

    def test_clean_clusters_listing_has_no_limitation(self):
        def fake_run(cmd, *args, **kwargs):
            if "subnets" in cmd:
                return (0, json.dumps([subnet("gke", "10.0.0.0/20")]), "")
            return (0, "[]", "WARNING: some unrelated notice" if "clusters" in cmd else "")

        skipped, active = [], []
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run):
            usage = networking_audit.read_subnet_usage(["p1"])
            networking_audit.audit_subnet_capacity(["p1"], usage, skipped, active)
        self.assertNotIn("limitations", active[0])


def project_entry(project):
    """The `project/<id>` entry SOP 2.1's merge sits beside, carrying the other four checks."""
    return {
        "name": f"project/{project}",
        "location": "global",
        "project": project,
        "checks_run": [
            {"check": "cloud-nat-exhaustion", "command": f"gcloud compute routers list --project={project} '{na.ROUTERS_FORMAT}'"},
            {"check": "psc-routing-deadlock", "command": f"gcloud compute forwarding-rules list --project {project} --format=json"},
            {"check": "mtu-packet-fragmentation", "command": f"gcloud compute networks list --project={project} '{na.NETWORKS_FORMAT}'"},
            {"check": "cloud-armor-false-positive", "command": f"gcloud compute security-policies list --project={project} '{na.SECURITY_POLICIES_FORMAT}'"},
        ],
        "checks_not_applicable": [{
            "check": "subnet-ip-exhaustion",
            "reason": "Subnet IP capacity is audited per individual subnet scope entry.",
        }],
    }


def validate(test, findings, skipped, active, projects):
    """Validates a document holding the sweep's output, merged as SOP 2.1 says."""
    sys.path.insert(0, FLEET_AUDIT_SCRIPTS)
    test.addCleanup(sys.path.remove, FLEET_AUDIT_SCRIPTS)
    import audit_report

    doc = {
        "audit": "gcp-networking-fabric-audit",
        "scope": {"clusters": [*active, *(project_entry(p) for p in projects)], "skipped": skipped},
        "findings": findings,
    }
    audit_report.validate_findings(json.loads(json.dumps(doc)), "gcp-networking-fabric-audit")


class SharedVpcTest(unittest.TestCase):
    """Service-project clusters and VMs on a host project's subnet."""

    HOST_SUBNETS = [subnet("shared", "10.0.0.0/29", [("pods", "10.4.0.0/20")], project="host")]

    def service_reads(self, util=0.95, **extra):
        return {
            "subnets": [],
            "clusters": [gke_cluster("svc-c", "shared", "pods", util, [("svc-pool", "pods", util, 24)],
                                     subnet_project="host")],
            "instances": [{"networkInterfaces": [{"networkIP": f"10.0.0.{i}", "subnetwork": HOST_LINK.format("shared")}]}
                          for i in (2, 3, 4)],
            **extra,
        }

    def test_host_subnet_counts_service_project_clusters_and_nodes(self):
        findings, skipped, active, _ = subnet_sweep(
            ["host", "svc"], fleet_reads({"host": {"subnets": self.HOST_SUBNETS}, "svc": self.service_reads()})
        )
        self.assertEqual(skipped, [])
        self.assertEqual([e["name"] for e in active], ["host/us-central1/shared"])
        self.assertNotIn("limitations", active[0])
        by_object = {f["object"]: f for f in findings}
        self.assertEqual(sorted(by_object), ["SecondaryRange/pods", "Subnet/shared"])
        pod = by_object["SecondaryRange/pods"]
        self.assertEqual(pod["cluster"], "host/us-central1/shared")
        self.assertIn("(10.4.0.0/20): GKE reports 95.0% allocated (cluster svc-c, node pool svc-pool)",
                      pod["evidence"]["excerpt"])
        self.assertTrue(pod["evidence"]["command"].startswith("gcloud container clusters list --project=svc "))
        primary = by_object["Subnet/shared"]
        self.assertIn("at least 7 of 8 addresses in use", primary["evidence"]["excerpt"])
        command = primary["evidence"]["command"]
        self.assertTrue(command.startswith("gcloud compute networks subnets list --project=host "))
        self.assertIn("gcloud compute instances list --project=svc ", command)
        validate(self, findings, skipped, active, ["host", "svc"])

    def test_failed_service_project_read_is_a_skipped_row_not_a_host_limitation(self):
        findings, skipped, active, _ = subnet_sweep(
            ["host", "svc"],
            fleet_reads({
                "host": {"subnets": self.HOST_SUBNETS},
                "svc": {**self.service_reads(), "clusters": (None, "clusters list failed (1): PERMISSION_DENIED")},
            }),
        )
        self.assertEqual([f["object"] for f in findings], ["Subnet/shared"])
        # The host's own reads succeeded, so its subnet carries no limitation; the
        # service project owns no subnet entry, so its failure is a skipped row.
        self.assertNotIn("limitations", active[0])
        self.assertEqual([t["cluster"] for t in skipped], ["svc/UNREAD_SUBNET_USAGE"])
        self.assertIn("Pod ranges not read: `gcloud container clusters list --project=svc", skipped[0]["reason"])
        self.assertIn("PERMISSION_DENIED", skipped[0]["reason"])
        validate(self, findings, skipped, active, ["host", "svc"])

    def test_failed_read_marks_only_its_own_projects_subnets(self):
        # A host bound with compute.viewer alone: its clusters read is refused,
        # its compute reads succeed. Only its own subnet carries the limitation.
        findings, skipped, active, _ = subnet_sweep(
            ["host", "svc"],
            fleet_reads({
                "host": {"subnets": self.HOST_SUBNETS,
                         "clusters": (None, "clusters list failed (1): PERMISSION_DENIED")},
                "svc": {**self.service_reads(), "subnets": [subnet("own", "10.8.0.0/24", project="svc")]},
            }),
        )
        by_name = {e["name"]: e for e in active}
        self.assertIn("Pod ranges not read: `gcloud container clusters list --project=host",
                      by_name["host/us-central1/shared"]["limitations"])
        self.assertNotIn("limitations", by_name["svc/us-central1/own"])
        self.assertEqual(skipped, [])
        validate(self, findings, skipped, active, ["host", "svc"])

    def test_service_project_failure_is_recorded_under_check_all(self):
        """Under the default `--check all` the project targets must not hide it."""
        fake_subnet_reads = fleet_reads({
            "host": {"subnets": self.HOST_SUBNETS},
            "svc": {**self.service_reads(), "clusters": (None, "clusters list failed (1): PERMISSION_DENIED")},
        })
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_gcloud_json", side_effect=fake_subnet_reads), \
                patch.object(networking_audit, "collect_project_target",
                             side_effect=lambda p, *_: {"name": f"project/{p}", "project": p, "location": "global",
                                                    "outcome": "collected", "commands": [], "candidates": [],
                                                    "checks_not_applicable": []}), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        by_name = {e["name"]: e for e in manifest["clusters"]}
        self.assertIn("project/svc", by_name)
        self.assertEqual(by_name["svc/UNREAD_SUBNET_USAGE"]["outcome"], "gate-failed")
        self.assertIn("PERMISSION_DENIED", by_name["svc/UNREAD_SUBNET_USAGE"]["error"])

    def test_pod_range_on_out_of_scope_host_subnet_keeps_its_finding(self):
        findings, skipped, active, _ = subnet_sweep(["svc"], fleet_reads({"svc": self.service_reads()}))
        self.assertEqual(skipped, [])
        self.assertEqual([e["name"] for e in active], ["host/us-central1/shared"])
        entry = active[0]
        self.assertEqual((entry["project"], entry["location"]), ("host", "us-central1"))
        self.assertIn("subnet shared was not listed because host is outside this run's scope", entry["limitations"])
        self.assertIn("only the Pod ranges GKE reports on it were measured", entry["limitations"])
        self.assertTrue(entry["checks_run"][0]["command"].startswith("gcloud container clusters list --project=svc "))
        # Only the Pod range: the VMs on the unlisted subnet are not measured against a range nobody read.
        self.assertEqual([f["object"] for f in findings], ["SecondaryRange/pods"])
        self.assertEqual(findings[0]["cluster"], "host/us-central1/shared")
        self.assertEqual(
            findings[0]["evidence"]["excerpt"],
            "Pod range pods: GKE reports 95.0% allocated (cluster svc-c, node pool svc-pool)",
        )
        validate(self, findings, skipped, active, ["svc"])

    def test_quiet_pod_range_on_out_of_scope_host_subnet_is_still_recorded(self):
        findings, skipped, active, _ = subnet_sweep(["svc"], fleet_reads({"svc": self.service_reads(util=0.5)}))
        self.assertEqual(findings, [])
        self.assertEqual([e["name"] for e in active], ["host/us-central1/shared"])
        self.assertIn("host is outside this run's scope", active[0]["limitations"])
        validate(self, findings, skipped, active, ["svc"])

    def test_pod_range_on_unlistable_host_subnet_keeps_its_finding(self):
        findings, skipped, active, _ = subnet_sweep(
            ["host", "svc"],
            fleet_reads({
                "host": {"subnets": (None, "subnets list failed (1): PERMISSION_DENIED")},
                "svc": self.service_reads(),
            }),
        )
        self.assertEqual([t["cluster"] for t in skipped], ["host/UNENUMERATED_SUBNETS"])
        self.assertEqual([e["name"] for e in active], ["host/us-central1/shared"])
        self.assertIn("the subnet listing of host failed (see host/UNENUMERATED_SUBNETS)", active[0]["limitations"])
        self.assertEqual([f["object"] for f in findings], ["SecondaryRange/pods"])
        validate(self, findings, skipped, active, ["host", "svc"])


class SubnetCommandsTest(unittest.TestCase):
    def test_instances_read_is_the_project_check_s_read(self):
        # One read serves the subnet sweep and the firewall check.
        self.assertEqual(
            networking_audit.subnet_commands("p1")["instances"],
            networking_audit.project_commands("p1")["instances"],
        )

    def test_reads_pass_command_policy_and_fit_checks_run(self):
        sys.path.insert(0, PLATFORM_SCRIPTS)
        sys.path.insert(0, FLEET_AUDIT_SCRIPTS)
        self.addCleanup(sys.path.remove, PLATFORM_SCRIPTS)
        self.addCleanup(sys.path.remove, FLEET_AUDIT_SCRIPTS)
        import audit_report
        import command_policy

        # The longest project id GCP allows.
        cmds = networking_audit.subnet_commands("p" * 30)
        for role, argv in cmds.items():
            decision = command_policy.evaluate(argv)
            self.assertTrue(decision.allowed, f"{role}: {decision}")
        self.assertLessEqual(len(networking_audit.command_text(*cmds.values())), audit_report.MAX_COMMAND_CHARS)


class RunCmdTest(unittest.TestCase):
    def test_timeout_is_a_failed_read(self):
        with patch("subprocess.run", side_effect=networking_audit.subprocess.TimeoutExpired(["gcloud"], 60)):
            rc, stdout, stderr = networking_audit.run_cmd(["gcloud", "compute", "instances", "list"])
        self.assertEqual((rc, stdout), (-1, ""))
        self.assertIn("timed out after 300 seconds", stderr)


class CheckRoutingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.output = os.path.join(self._tmp.name, "manifest.json")

    def run_main(self, *extra):
        def no_gcloud(cmd, *args, **kwargs):
            raise AssertionError(f"the test ran gcloud: {cmd}")

        with patch.object(networking_audit, "get_target_projects", return_value=["p1"]), \
                patch.object(networking_audit, "run_cmd", side_effect=no_gcloud), \
                patch.object(networking_audit, "read_subnet_usage", return_value={}), \
                patch.object(networking_audit, "collect_project_target", return_value=None) as project, \
                patch.object(networking_audit, "subnet_targets", return_value=[]) as subnets, \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("sys.stderr", new_callable=io.StringIO):
            networking_audit.main(["--output", self.output, *extra])
        return project.call_count, subnets.call_count

    def test_check_flag_picks_the_sweep(self):
        self.assertEqual(self.run_main(), (1, 1))
        self.assertEqual(self.run_main("--check", "all"), (1, 1))
        self.assertEqual(self.run_main("--check", "subnet-ip-exhaustion"), (0, 1))
        # The value PSC had when it was the only project-level check here.
        self.assertEqual(self.run_main("--check", "psc-routing-deadlock"), (1, 0))

    def test_subnet_manifest_carries_the_sweep_s_entries_and_findings(self):
        """#2468's sweep, unchanged, read through the manifest: one collected
        target per subnet carrying its findings as candidates, a skipped row as
        a gate-failed target."""
        small = SUBNET_LINK.format("small")
        fake = reads(
            subnets=[
                subnet("small", "10.0.0.0/29"),
                subnet("gke", "10.0.16.0/20", [("pods", "10.4.0.0/20"), ("services", "10.8.0.0/24")]),
            ],
            clusters=[gke_cluster("c", "gke", "pods", 0.97, [("pool", "pods", 0.97, 24)])],
            instances=[{"networkInterfaces": [{"networkIP": f"10.0.0.{i}", "subnetwork": small}]} for i in (2, 3, 4)],
            addresses=(None, "gcloud compute addresses list failed (1): PERMISSION_DENIED"),
        )
        with patch.object(networking_audit, "run_gcloud_json", side_effect=fake), \
                patch("sys.stderr", new_callable=io.StringIO):
            entries = networking_audit.subnet_targets(["p1"])
        by_name = {entry["name"]: entry for entry in entries}
        self.assertEqual(sorted(by_name), ["p1/us-central1/gke", "p1/us-central1/small"])
        for entry in entries:
            self.assertEqual(entry["outcome"], "collected")
            self.assertEqual(entry["checks_not_applicable"], [])
            self.assertEqual([c["check"] for c in entry["commands"]], ["subnet-ip-exhaustion"])
            self.assertEqual(entry["commands"][0]["rc"], 0)
            self.assertIn("internal addresses not read", entry["limitations"])
        self.assertEqual([c["object"] for c in by_name["p1/us-central1/small"]["candidates"]], ["Subnet/small"])
        pod = by_name["p1/us-central1/gke"]["candidates"][0]
        self.assertEqual(pod["object"], "SecondaryRange/pods")
        self.assertEqual(pod["severity"], "critical")
        self.assertIn("GKE reports 97.0% allocated", pod["excerpt"])
        self.assertTrue(pod["command"].startswith("gcloud container clusters list --project=p1 "))
        self.assertNotIn("recommendation", pod)

    def test_a_skipped_subnet_row_is_a_gate_failed_target(self):
        fake = reads(subnets=(None, "subnets list failed (1): PERMISSION_DENIED"))
        with patch.object(networking_audit, "run_gcloud_json", side_effect=fake), \
                patch("sys.stderr", new_callable=io.StringIO):
            entries = networking_audit.subnet_targets(["p1"])
        self.assertEqual([(e["name"], e["outcome"]) for e in entries], [("p1/UNENUMERATED_SUBNETS", "gate-failed")])
        self.assertIn("PERMISSION_DENIED", entries[0]["error"])


na = networking_audit


class RouterNatTest(unittest.TestCase):
    def router(self, **overrides):
        base = {
            "name": "nat-router",
            "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-central1",
            "nats": [{"name": "nat-gw", "natIpAllocateOption": "AUTO_ONLY", "enableDynamicPortAllocation": True, "maxPortsPerVm": 4096}],
        }
        base.update(overrides)
        return base

    def test_flags_missing_auto_allocated_ip(self):
        status = {"result": {"natStatus": [{"name": "nat-gw", "autoAllocatedNatIps": []}]}}
        hit = na.check_router_nat(self.router(), status, {})
        self.assertEqual(hit["object"], "Router/us-central1/nat-router")
        self.assertIn("no auto-allocated external IP", hit["excerpt"])

    def test_two_same_named_routers_in_two_regions_are_two_objects(self):
        """Both land in the one `project/<p>` target, so a bare name would give
        them one finding identity and `finish` would refuse the document."""
        status = {"result": {"natStatus": [{"name": "nat-gw", "autoAllocatedNatIps": []}]}}
        east = self.router(region="https://www.googleapis.com/compute/v1/projects/p/regions/us-east4")
        objects = {
            na.check_router_nat(self.router(), status, {})["object"],
            na.check_router_nat(east, status, {})["object"],
        }
        self.assertEqual(objects, {"Router/us-central1/nat-router", "Router/us-east4/nat-router"})

    def test_does_not_flag_healthy_auto_allocation(self):
        status = {"result": {"natStatus": [{"name": "nat-gw", "autoAllocatedNatIps": ["34.1.2.3"]}]}}
        mappings = {"nat-gw": [{"instanceName": "vm-1", "interfaceNatMappings": [{"numTotalNatPorts": 512}]}]}
        hit = na.check_router_nat(self.router(), status, mappings)
        self.assertIsNone(hit)

    def test_flags_port_ceiling_at_80_percent(self):
        status = {"result": {"natStatus": [{"name": "nat-gw", "autoAllocatedNatIps": ["34.1.2.3"]}]}}
        mappings = {"nat-gw": [{"instanceName": "vm-1", "interfaceNatMappings": [{"numTotalNatPorts": 3277}]}]}  # 80.0% of 4096
        hit = na.check_router_nat(self.router(), status, mappings)
        self.assertIn("vm-1", hit["excerpt"])
        self.assertIn("3277/4096", hit["excerpt"])

    def test_static_allocation_is_never_measured_against_its_own_reservation(self):
        """With dynamic port allocation off, Cloud NAT hands every VM exactly
        `minPortsPerVm` ports, so `numTotalNatPorts` is the ceiling and the
        ratio is the constant 1.0. Measuring it flagged `critical` port
        exhaustion for every VM behind every stock gateway, every day."""
        router = self.router(nats=[{"name": "nat-gw", "natIpAllocateOption": "MANUAL_ONLY", "minPortsPerVm": 64, "natIps": ["34.1.2.3"]}])
        mappings = {"nat-gw": [{"instanceName": "vm-1", "interfaceNatMappings": [{"numTotalNatPorts": 64}]}]}
        self.assertIsNone(na.check_router_nat(router, None, mappings))

        # Same gateway on GCP's stock ceiling, which `routers list` omits.
        stock = self.router(nats=[{"name": "nat-gw", "natIpAllocateOption": "MANUAL_ONLY", "natIps": ["34.1.2.3"]}])
        self.assertIsNone(na.check_router_nat(stock, None, mappings))

    def test_a_dynamic_nat_on_the_default_ceiling_uses_the_dynamic_default(self):
        router = self.router(
            nats=[{"name": "nat-gw", "natIpAllocateOption": "MANUAL_ONLY", "enableDynamicPortAllocation": True, "natIps": ["34.1.2.3"]}]
        )
        mappings = {"nat-gw": [{"instanceName": "vm-1", "interfaceNatMappings": [{"numTotalNatPorts": 60000}]}]}  # 91.6% of 65536
        hit = na.check_router_nat(router, None, mappings)
        self.assertIn("60000/65536", hit["excerpt"])

    def test_two_gateways_on_one_router_do_not_cross_attribute(self):
        """A router's mapping used to be read once, unfiltered, and compared
        against each gateway's ceiling in turn -- so `wide`'s VM at 4096 ports
        was measured a second time against `narrow`'s 1024 and reported at
        400%. Each gateway is keyed to its own `--nat-name` read."""
        router = self.router(
            nats=[
                {"name": "wide", "natIpAllocateOption": "MANUAL_ONLY", "enableDynamicPortAllocation": True, "maxPortsPerVm": 8192, "natIps": ["34.1.2.3"]},
                {"name": "narrow", "natIpAllocateOption": "MANUAL_ONLY", "enableDynamicPortAllocation": True, "maxPortsPerVm": 1024, "natIps": ["34.1.2.4"]},
            ]
        )
        mappings = {
            "wide": [{"instanceName": "busy-vm", "interfaceNatMappings": [{"numTotalNatPorts": 4096}]}],  # 50% of 8192
            "narrow": [{"instanceName": "quiet-vm", "interfaceNatMappings": [{"numTotalNatPorts": 64}]}],  # 6% of 1024
        }
        self.assertIsNone(na.check_router_nat(router, None, mappings))

    def test_no_mapping_data_is_not_a_crash(self):
        hit = na.check_router_nat(self.router(), {"result": {"natStatus": [{"name": "nat-gw", "autoAllocatedNatIps": ["1.2.3.4"]}]}}, None)
        self.assertIsNone(hit)


class PscRoutingTest(unittest.TestCase):
    def test_flags_rejected_service_attachment(self):
        hits = na.check_psc_routing(
            [{"name": "psc-ep-1", "target": "projects/p/regions/us-central1/serviceAttachments/sa-1", "pscConnectionStatus": "REJECTED"}]
        )
        self.assertEqual(hits, [{"object": "ForwardingRule/global/psc-ep-1", "excerpt": "pscConnectionStatus: REJECTED"}])

    def test_a_regional_rule_carries_its_region_in_the_object(self):
        hits = na.check_psc_routing(
            [
                {
                    "name": "psc-ep-1",
                    "region": "https://www.googleapis.com/compute/v1/projects/p/regions/us-east4",
                    "target": "projects/p/regions/us-east4/serviceAttachments/sa-1",
                    "pscConnectionStatus": "CLOSED",
                }
            ]
        )
        self.assertEqual(hits[0]["object"], "ForwardingRule/us-east4/psc-ep-1")

    def test_does_not_flag_accepted(self):
        hits = na.check_psc_routing(
            [{"name": "psc-ep-2", "target": "projects/p/regions/us-central1/serviceAttachments/sa-2", "pscConnectionStatus": "ACCEPTED"}]
        )
        self.assertEqual(hits, [])

    def test_ignores_non_psc_forwarding_rules(self):
        hits = na.check_psc_routing([{"name": "lb-rule", "target": "projects/p/global/targetHttpProxies/lb", "pscConnectionStatus": ""}])
        self.assertEqual(hits, [])

    def test_empty_list(self):
        self.assertEqual(na.check_psc_routing([]), [])


class MtuMismatchTest(unittest.TestCase):
    def test_flags_active_peering_with_differing_mtu(self):
        networks = [
            {"name": "vpc-a", "mtu": 1460, "peerings": [{"network": ".../networks/vpc-b", "state": "ACTIVE"}]},
            {"name": "vpc-b", "mtu": 1500, "peerings": [{"network": ".../networks/vpc-a", "state": "ACTIVE"}]},
        ]
        hits = na.check_mtu_mismatch(networks, "p")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "NetworkPeering/vpc-a--vpc-b")

    def test_does_not_double_count_the_pair_from_both_sides(self):
        networks = [
            {"name": "vpc-a", "mtu": 1460, "peerings": [{"network": ".../networks/vpc-b", "state": "ACTIVE"}]},
            {"name": "vpc-b", "mtu": 1500, "peerings": [{"network": ".../networks/vpc-a", "state": "ACTIVE"}]},
        ]
        hits = na.check_mtu_mismatch(networks, "p")
        self.assertEqual(len(hits), 1)

    def test_does_not_flag_matching_mtu(self):
        networks = [
            {"name": "vpc-a", "mtu": 1460, "peerings": [{"network": ".../networks/vpc-b", "state": "ACTIVE"}]},
            {"name": "vpc-b", "mtu": 1460, "peerings": [{"network": ".../networks/vpc-a", "state": "ACTIVE"}]},
        ]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])

    def test_does_not_flag_inactive_peering(self):
        networks = [
            {"name": "vpc-a", "mtu": 1460, "peerings": [{"network": ".../networks/vpc-b", "state": "INACTIVE"}]},
            {"name": "vpc-b", "mtu": 1500, "peerings": []},
        ]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])

    def test_peer_outside_this_project_is_not_a_crash(self):
        networks = [{"name": "vpc-a", "mtu": 1460, "peerings": [{"network": ".../networks/other-project-vpc", "state": "ACTIVE"}]}]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])

    def test_an_absent_mtu_key_is_the_default_and_still_mismatches(self):
        """The shape `networks list` actually returns, and the only one that fires.

        GCP omits `mtu` on every network left at 1460, so the mismatch that
        happens in practice -- a default network peered with one raised to 8896
        -- arrives with the key present on one side only.
        """
        networks = [
            {"name": "vpc-default", "peerings": [{"network": ".../networks/vpc-jumbo", "state": "ACTIVE"}]},
            {"name": "vpc-jumbo", "mtu": 8896, "peerings": [{"network": ".../networks/vpc-default", "state": "ACTIVE"}]},
        ]
        hits = na.check_mtu_mismatch(networks, "p")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "NetworkPeering/vpc-default--vpc-jumbo")
        self.assertIn("vpc-default mtu=1460", hits[0]["excerpt"])
        self.assertIn("vpc-jumbo mtu=8896", hits[0]["excerpt"])

    def test_two_networks_both_silent_about_mtu_agree(self):
        networks = [
            {"name": "vpc-a", "peerings": [{"network": ".../networks/vpc-b", "state": "ACTIVE"}]},
            {"name": "vpc-b", "peerings": [{"network": ".../networks/vpc-a", "state": "ACTIVE"}]},
        ]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])

    def test_a_silent_network_matches_one_that_spells_the_default_out(self):
        networks = [
            {"name": "vpc-a", "peerings": [{"network": ".../networks/vpc-b", "state": "ACTIVE"}]},
            {"name": "vpc-b", "mtu": 1460, "peerings": [{"network": ".../networks/vpc-a", "state": "ACTIVE"}]},
        ]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])

    def test_an_unlisted_peer_is_not_defaulted_into_a_mismatch(self):
        """Absent from the listing is unknown; absent `mtu` on a listed network is 1460.

        Collapsing the two would invent a finding against every jumbo-MTU VPC
        peered out to another project.
        """
        networks = [{"name": "vpc-jumbo", "mtu": 8896, "peerings": [{"network": ".../networks/elsewhere", "state": "ACTIVE"}]}]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])

    def test_a_peer_in_another_project_does_not_resolve_to_the_local_namesake(self):
        """`default` is the most common network name in GCP, so a bare-name
        lookup resolves a cross-project peering to this project's `default` and
        compares the wrong two MTUs. Both sides here are 8896 — a healthy
        peering — and the only way to report one is to have compared
        `vpc-jumbo` against the local `default` instead.
        """
        networks = [
            {
                "name": "default",
                "selfLink": "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
                "peerings": [],
            },
            {
                "name": "vpc-jumbo",
                "selfLink": "https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-jumbo",
                "mtu": 8896,
                "peerings": [
                    {
                        "network": "https://www.googleapis.com/compute/v1/projects/other-proj/global/networks/default",
                        "state": "ACTIVE",
                    }
                ],
            },
        ]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])

    def test_a_peer_in_this_project_still_resolves_through_its_self_link(self):
        """The other half of the pair: same URL shape, same project, so the
        lookup must hit. Without it the fix above would be a check that never
        fires rather than one that stopped colliding.
        """
        networks = [
            {
                "name": "default",
                "selfLink": "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
                "peerings": [
                    {
                        "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-jumbo",
                        "state": "ACTIVE",
                    }
                ],
            },
            {
                "name": "vpc-jumbo",
                "selfLink": "https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-jumbo",
                "mtu": 8896,
                "peerings": [],
            },
        ]
        hits = na.check_mtu_mismatch(networks, "p")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "NetworkPeering/default--vpc-jumbo")
        self.assertIn("default mtu=1460", hits[0]["excerpt"])
        self.assertIn("vpc-jumbo mtu=8896", hits[0]["excerpt"])

    def test_a_peering_given_as_a_partial_url_resolves(self):
        """`NetworkPeering.network` is documented as a full *or* partial URL.

        A partial one carries no `projects/` segment, so keying it as a bare
        name left it unable to join a `selfLink`-keyed listing: a real
        1460-vs-8896 mismatch read clean, with nothing logged. Relative means
        the audited project, so it is qualified with it.
        """
        networks = [
            {
                "name": "default",
                "selfLink": "https://www.googleapis.com/compute/v1/projects/p/global/networks/default",
                "peerings": [
                    {"network": "global/networks/vpc-jumbo", "state": "ACTIVE"}
                ],
            },
            {
                "name": "vpc-jumbo",
                "selfLink": "https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-jumbo",
                "mtu": 8896,
                "peerings": [],
            },
        ]
        hits = na.check_mtu_mismatch(networks, "p")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "NetworkPeering/default--vpc-jumbo")

    def test_a_listing_entry_without_a_self_link_still_joins_a_full_url(self):
        """The check must not depend on `networks list` emitting `selfLink`.

        If it stops, every entry keys on its bare name, a fully-qualified
        `peerings[].network` matches none of them, and the check reports clean
        for the whole project without erroring -- the silent blind spot this
        file refuses to accept for the PSC filter. Qualifying a `selfLink`-less
        entry with the audited project is what keeps the join working.
        """
        networks = [
            {
                "name": "default",
                "peerings": [
                    {
                        "network": "https://www.googleapis.com/compute/v1/projects/p/global/networks/vpc-jumbo",
                        "state": "ACTIVE",
                    }
                ],
            },
            {"name": "vpc-jumbo", "mtu": 8896, "peerings": []},
        ]
        hits = na.check_mtu_mismatch(networks, "p")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "NetworkPeering/default--vpc-jumbo")

    def test_qualifying_a_relative_peer_does_not_reach_another_project(self):
        """The control for both tests above: qualification uses the audited
        project, so a `selfLink`-less listing does not become a namespace a
        cross-project peering can accidentally land in.
        """
        networks = [
            {
                "name": "vpc-jumbo",
                "mtu": 8896,
                "peerings": [
                    {
                        "network": "https://www.googleapis.com/compute/v1/projects/other-proj/global/networks/default",
                        "state": "ACTIVE",
                    }
                ],
            },
            {"name": "default", "peerings": []},
        ]
        self.assertEqual(na.check_mtu_mismatch(networks, "p"), [])


class CloudArmorTest(unittest.TestCase):
    def test_flags_preview_rule_on_production_backend(self):
        policies = [{"name": "waf-1", "rules": [{"priority": 1000, "preview": True}, {"priority": 2147483647, "preview": False}]}]
        backends = [{"name": "checkout-api", "securityPolicy": ".../securityPolicies/waf-1"}]
        hits = na.check_cloud_armor(policies, backends)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "SecurityPolicy/waf-1")
        self.assertIn("checkout-api", hits[0]["excerpt"])

    def test_does_not_flag_preview_on_staging_backend(self):
        policies = [{"name": "waf-1", "rules": [{"priority": 1000, "preview": True}]}]
        backends = [{"name": "checkout-staging", "securityPolicy": ".../securityPolicies/waf-1"}]
        self.assertEqual(na.check_cloud_armor(policies, backends), [])

    def test_ignores_the_implicit_default_rule_in_preview(self):
        policies = [{"name": "waf-1", "rules": [{"priority": 2147483647, "preview": True}]}]
        backends = [{"name": "checkout-api", "securityPolicy": ".../securityPolicies/waf-1"}]
        self.assertEqual(na.check_cloud_armor(policies, backends), [])

    def test_flags_conflicting_priorities_on_a_production_backend(self):
        policies = [{"name": "waf-2", "rules": [{"priority": 1000}, {"priority": 1000}]}]
        backends = [{"name": "checkout-api", "securityPolicy": ".../securityPolicies/waf-2"}]
        hits = na.check_cloud_armor(policies, backends)
        self.assertIn("conflicting rule priorities: [1000]", hits[0]["excerpt"])

    def test_the_production_gate_governs_the_priority_limb_too(self):
        """§2.5's Do-NOT-flag rule is written about the check, not about its
        first condition. Gating only the preview branch reported a priority
        collision on every policy in the project — including ones protecting a
        `dev` backend and ones protecting nothing at all, where the effective
        policy governs no traffic to be unpredictable about."""
        policies = [{"name": "waf-2", "rules": [{"priority": 1000}, {"priority": 1000}]}]
        for label, backends in (
            ("unattached", []),
            ("staging only", [{"name": "checkout-staging", "securityPolicy": ".../securityPolicies/waf-2"}]),
        ):
            with self.subTest(label):
                self.assertEqual(na.check_cloud_armor(policies, backends), [])

    def test_unattached_policy_is_never_flagged_for_preview(self):
        policies = [{"name": "waf-3", "rules": [{"priority": 1000, "preview": True}]}]
        self.assertEqual(na.check_cloud_armor(policies, []), [])


NETWORK = "https://www.googleapis.com/compute/v1/projects/p1/global/networks/default"
OTHER_NETWORK = "https://www.googleapis.com/compute/v1/projects/p1/global/networks/isolated"


def public_node(name="node-1", ip="203.0.113.7", network=NETWORK, **extra):
    return {
        "name": name,
        "networkInterfaces": [{"network": network, "accessConfigs": [{"natIP": ip}]}],
        **extra,
    }


def world_open(name="allow-ssh", ports=("22",), **extra):
    return {
        "name": name,
        "network": NETWORK,
        "direction": "INGRESS",
        "sourceRanges": ["0.0.0.0/0"],
        "allowed": [{"IPProtocol": "tcp", "ports": list(ports)}],
        **extra,
    }


class WorldOpenIngressTest(unittest.TestCase):
    def test_flags_a_world_open_management_port_reaching_a_public_instance(self):
        hits = na.check_world_open_ingress([world_open()], [public_node()], "p1")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "FirewallRule/allow-ssh")
        self.assertIn("22 (SSH)", hits[0]["excerpt"])
        self.assertIn("node-1 (203.0.113.7)", hits[0]["excerpt"])

    def test_a_web_port_is_never_a_finding(self):
        """GKE writes one `k8s-fw-<hash>` rule per LoadBalancer Service, each
        opening 80 or 443 to 0.0.0.0/0 because that is what the Service asked
        for. Five of them sit on this fleet; admitting the web ports would
        report every one as critical, daily."""
        for port in ("80", "443", "8080"):
            with self.subTest(port):
                rule = world_open(name=f"k8s-fw-{port}", ports=(port,))
                self.assertEqual(na.check_world_open_ingress([rule], [public_node()], "p1"), [])

    def test_a_private_source_range_is_never_a_finding(self):
        rule = world_open(**{"sourceRanges": ["10.128.0.0/9"]})
        self.assertEqual(na.check_world_open_ingress([rule], [public_node()], "p1"), [])

    def test_a_non_tcp_protocol_is_never_a_finding(self):
        rule = dict(world_open(), allowed=[{"IPProtocol": "icmp"}])
        self.assertEqual(na.check_world_open_ingress([rule], [public_node()], "p1"), [])

    def test_a_disabled_or_egress_rule_is_never_a_finding(self):
        for label, overrides in (
            ("disabled", {"disabled": True}),
            ("egress", {"direction": "EGRESS"}),
        ):
            with self.subTest(label):
                self.assertEqual(
                    na.check_world_open_ingress([world_open(**overrides)], [public_node()], "p1"), []
                )

    def test_no_instance_holds_an_external_ip_so_nothing_is_reachable(self):
        """A firewall grants reach only to instances the source range can dial.
        The rule is a latent misconfiguration then, not the exposure this
        check's impact describes -- the same reading §2.5 gives a Cloud Armor
        policy attached to no backend."""
        private = {"name": "node-1", "networkInterfaces": [{"network": NETWORK, "accessConfigs": []}]}
        self.assertEqual(na.check_world_open_ingress([world_open()], [private], "p1"), [])

    def test_a_public_instance_on_another_network_does_not_count(self):
        elsewhere = public_node(network=OTHER_NETWORK)
        self.assertEqual(na.check_world_open_ingress([world_open()], [elsewhere], "p1"), [])

    def test_target_tags_scope_the_rule_to_the_instances_carrying_them(self):
        rule = world_open(targetTags=["bastion"])
        untagged = public_node(name="node-1")
        tagged = public_node(name="bastion-1", ip="203.0.113.9", tags={"items": ["bastion"]})
        self.assertEqual(na.check_world_open_ingress([rule], [untagged], "p1"), [])
        hits = na.check_world_open_ingress([rule], [untagged, tagged], "p1")
        self.assertEqual(len(hits), 1)
        self.assertIn("bastion-1 (203.0.113.9)", hits[0]["excerpt"])
        self.assertNotIn("node-1 (", hits[0]["excerpt"])

    def test_target_service_accounts_scope_the_rule_the_same_way(self):
        rule = world_open(targetServiceAccounts=["ops@p1.iam.gserviceaccount.com"])
        other = public_node(name="node-1", serviceAccounts=[{"email": "apps@p1.iam.gserviceaccount.com"}])
        match = public_node(name="ops-1", ip="203.0.113.9", serviceAccounts=[{"email": "ops@p1.iam.gserviceaccount.com"}])
        self.assertEqual(na.check_world_open_ingress([rule], [other], "p1"), [])
        hits = na.check_world_open_ingress([rule], [other, match], "p1")
        self.assertIn("ops-1", hits[0]["excerpt"])

    def test_an_absent_ports_key_opens_every_management_port(self):
        """`{"IPProtocol": "tcp"}` with no `ports` is the API's encoding for
        every port, not an omission. Reading it as "names none, opens none"
        would let the rule that opens all 65535 read cleaner than one naming
        22."""
        rule = dict(world_open(), allowed=[{"IPProtocol": "tcp"}])
        hits = na.check_world_open_ingress([rule], [public_node()], "p1")
        self.assertEqual(len(hits), 1)
        for port, label in na.MANAGEMENT_PORTS.items():
            self.assertIn(f"{port} ({label})", hits[0]["excerpt"])

    def test_a_port_range_is_expanded_and_a_protocol_of_all_carries_tcp(self):
        for label, allowed in (
            ("range", [{"IPProtocol": "tcp", "ports": ["20-30"]}]),
            ("protocol all", [{"IPProtocol": "all", "ports": ["22"]}]),
            ("protocol number", [{"IPProtocol": "6", "ports": ["22"]}]),
        ):
            with self.subTest(label):
                rule = dict(world_open(), allowed=allowed)
                hits = na.check_world_open_ingress([rule], [public_node()], "p1")
                self.assertIn("22 (SSH)", hits[0]["excerpt"])

    def test_one_finding_per_rule_however_many_ports_it_opens(self):
        rule = world_open(ports=("22", "3389", "5432"))
        hits = na.check_world_open_ingress([rule], [public_node()], "p1")
        self.assertEqual(len(hits), 1)
        for fragment in ("22 (SSH)", "3389 (RDP)", "5432 (PostgreSQL)"):
            self.assertIn(fragment, hits[0]["excerpt"])

    def test_a_blanket_higher_priority_deny_shadows_the_rule(self):
        """A hardened VPC is routinely a deny-all ingress over narrow allows.
        Reporting the allows underneath it would be wrong about every one."""
        allow = world_open(priority=1000)
        deny = {
            "name": "deny-all",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": 100,
            "sourceRanges": ["0.0.0.0/0"],
            "denied": [{"IPProtocol": "tcp"}],
        }
        self.assertEqual(na.check_world_open_ingress([allow, deny], [public_node()], "p1"), [])

    def test_a_deny_that_does_not_outrank_the_allow_shadows_nothing(self):
        allow = world_open(priority=100)
        deny = {
            "name": "deny-all",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": 1000,
            "sourceRanges": ["0.0.0.0/0"],
            "denied": [{"IPProtocol": "tcp"}],
        }
        self.assertEqual(len(na.check_world_open_ingress([allow, deny], [public_node()], "p1")), 1)

    def test_a_target_scoped_deny_is_not_treated_as_blanket(self):
        """Whether it covers the instances found reachable is undecidable here,
        and assuming it does hides a live exposure."""
        allow = world_open(priority=1000)
        deny = {
            "name": "deny-bastion",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": 100,
            "targetTags": ["bastion"],
            "sourceRanges": ["0.0.0.0/0"],
            "denied": [{"IPProtocol": "tcp"}],
        }
        self.assertEqual(len(na.check_world_open_ingress([allow, deny], [public_node()], "p1")), 1)

    def test_a_deny_covering_only_some_ports_leaves_the_rest_reported(self):
        allow = world_open(ports=("22", "3389"), priority=1000)
        deny = {
            "name": "deny-ssh",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": 100,
            "sourceRanges": ["0.0.0.0/0"],
            "denied": [{"IPProtocol": "tcp", "ports": ["22"]}],
        }
        hits = na.check_world_open_ingress([allow, deny], [public_node()], "p1")
        self.assertEqual(len(hits), 1)
        self.assertIn("3389 (RDP)", hits[0]["excerpt"])
        self.assertNotIn("22 (SSH)", hits[0]["excerpt"])

    def test_the_excerpt_caps_the_names_and_counts_the_rest(self):
        nodes = [public_node(name=f"node-{i}", ip=f"203.0.113.{i}") for i in range(10)]
        hits = na.check_world_open_ingress([world_open()], nodes, "p1")
        self.assertIn("10 instance(s)", hits[0]["excerpt"])
        self.assertIn(f"+{10 - na.MAX_NAMED_EXPOSED_INSTANCES} more", hits[0]["excerpt"])

    def test_the_excerpt_attributes_the_count_to_what_the_identity_can_see(self):
        # The count is a floor: `compute instances list` hides GKE Autopilot
        # node VMs from a `roles/compute.viewer` caller, four of eighteen on the
        # reference install. Claiming it as the project's total would overstate
        # what the read establishes, so the wording is pinned here rather than
        # left to whoever next edits the f-string.
        hits = na.check_world_open_ingress([world_open()], [public_node()], "p1")
        self.assertIn("visible to the audit identity", hits[0]["excerpt"])

    def test_the_excerpt_says_when_nothing_narrows_the_target_scope(self):
        hits = na.check_world_open_ingress([world_open()], [public_node()], "p1")
        self.assertIn("no target restriction", hits[0]["excerpt"])

    def test_an_unparseable_port_spec_is_skipped_rather_than_crashing(self):
        rule = dict(world_open(), allowed=[{"IPProtocol": "tcp", "ports": ["not-a-port"]}])
        self.assertEqual(na.check_world_open_ingress([rule], [public_node()], "p1"), [])

    def test_severity_and_impact_are_registered_for_the_slug(self):
        emitted = na.emit("firewall-world-open-ingress", {"object": "FirewallRule/x", "excerpt": "y"}, "gcloud compute firewall-rules list")
        self.assertEqual(emitted["severity"], "critical")
        self.assertTrue(emitted["impact"])



PROJECT_SLUGS = [
    "cloud-nat-exhaustion",
    "psc-routing-deadlock",
    "mtu-packet-fragmentation",
    "cloud-armor-false-positive",
    "firewall-world-open-ingress",
    "missing-nodelocal-dnscache",
    "firewall-health-check-shadowed",
    "firewall-default-deny-missing-gke-rules",
]
# Every project check but the two cluster checks (`missing-nodelocal-dnscache`
# and `firewall-default-deny-missing-gke-rules`), which the clusters read feeds.
NOT_DNS_CACHE_SLUGS = [
    slug
    for slug in PROJECT_SLUGS
    if slug not in ("missing-nodelocal-dnscache", "firewall-default-deny-missing-gke-rules")
]


def dynamic_router(name="nat-router", nat="nat-gw"):
    return {
        "name": name,
        "region": "https://www.googleapis.com/compute/v1/projects/p1/regions/us-central1",
        "nats": [{"name": nat, "natIpAllocateOption": "MANUAL_ONLY", "enableDynamicPortAllocation": True,
                  "maxPortsPerVm": 4096, "natIps": ["34.1.2.3"]}],
    }


HOST_NETWORK = "https://www.googleapis.com/compute/v1/projects/host/global/networks/shared"


class WorldOpenPrecedenceAndFamilyTest(unittest.TestCase):
    def deny(self, priority, source):
        return {
            "name": "deny-all",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": priority,
            "sourceRanges": [source],
            "denied": [{"IPProtocol": "tcp"}],
        }

    def test_an_equal_priority_deny_blocks_the_allow(self):
        """GCP lets a deny win at equal priority."""
        allow = world_open(priority=1000)
        self.assertEqual(na.check_world_open_ingress([allow, self.deny(1000, "0.0.0.0/0")], [public_node()], "p1"), [])

    def test_an_ipv6_only_deny_does_not_cancel_an_ipv4_allow(self):
        allow = world_open(priority=1000)
        hits = na.check_world_open_ingress([allow, self.deny(100, "::/0")], [public_node()], "p1")
        self.assertEqual(len(hits), 1)

    def test_an_ipv6_only_allow_does_not_reach_an_ipv4_address(self):
        rule = world_open(sourceRanges=["::/0"])
        self.assertEqual(na.check_world_open_ingress([rule], [public_node()], "p1"), [])

    def test_an_ipv6_only_allow_reaches_an_external_ipv6_address(self):
        rule = world_open(sourceRanges=["::/0"])
        node = {
            "name": "v6-node",
            "networkInterfaces": [{"network": NETWORK, "ipv6AccessConfigs": [{"externalIpv6": "2001:db8::7"}]}],
        }
        self.assertEqual(len(na.check_world_open_ingress([rule], [node], "p1")), 1)


class WorldOpenDenyScopeTest(unittest.TestCase):
    """A DENY applies only to the instances it covers: its target and its
    destination ranges decide which ones."""

    def deny(self, ports=("22",), priority=100, **extra):
        return {
            "name": "deny-some",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": priority,
            "sourceRanges": ["0.0.0.0/0"],
            "denied": [{"IPProtocol": "tcp", "ports": list(ports)}],
            **extra,
        }

    def test_a_deny_for_one_destination_does_not_cancel_the_allow_for_all(self):
        rules = [world_open(), self.deny(destinationRanges=["10.99.0.5/32"])]
        self.assertEqual(len(na.check_world_open_ingress(rules, [public_node()], "p1")), 1)

    def test_a_deny_for_the_instance_address_blocks_that_instance(self):
        rules = [world_open(), self.deny(destinationRanges=["203.0.113.7/32"])]
        self.assertEqual(na.check_world_open_ingress(rules, [public_node()], "p1"), [])

    def test_a_target_scoped_deny_blocks_only_the_instances_it_targets(self):
        """The fixture's shape: a stock `default-allow-ssh` and a DENY on the
        tag of the planted VM."""
        allow = world_open(name="default-allow-ssh", ports=("22",), priority=65534)
        deny = self.deny(ports=("22", "3389"), priority=900, targetTags=["x"])
        tagged = public_node(name="node-1", tags={"items": ["x"]})
        self.assertEqual(na.check_world_open_ingress([allow, deny], [tagged], "p1"), [])
        other = public_node(name="node-2", ip="203.0.113.8")
        hits = na.check_world_open_ingress([allow, deny], [tagged, other], "p1")
        self.assertEqual(len(hits), 1)
        self.assertIn("node-2", hits[0]["excerpt"])
        self.assertNotIn("node-1", hits[0]["excerpt"])

    def test_a_stopped_target_is_decided_and_clear(self):
        rule = world_open(name="scoped", targetTags=["x"])
        stopped = public_node(name="old-1", status="TERMINATED", tags={"items": ["x"]})
        self.assertEqual(na.world_open_ingress([rule], [stopped], "p1"), ([], []))


class WorldOpenExternalAddressTest(unittest.TestCase):
    """Internet traffic arrives at an external address. The rules decide
    reachability for each external address on the rule's network."""

    def deny(self, ports=("22",), priority=100, source="0.0.0.0/0", **extra):
        return {
            "name": "deny-some",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": priority,
            "sourceRanges": [source],
            "denied": [{"IPProtocol": "tcp", "ports": list(ports)}],
            **extra,
        }

    def test_a_deny_for_an_internal_range_does_not_clear_the_external_address(self):
        node = {
            "name": "node-1",
            "networkInterfaces": [
                {"network": NETWORK, "networkIP": "10.128.0.5", "accessConfigs": [{"natIP": "203.0.113.7"}]}
            ],
        }
        rules = [world_open(), self.deny(destinationRanges=["10.128.0.0/9"])]
        self.assertEqual(len(na.check_world_open_ingress(rules, [node], "p1")), 1)

    def test_a_deny_that_matches_an_interface_on_another_network_does_not_clear(self):
        node = {
            "name": "node-1",
            "networkInterfaces": [
                {"network": NETWORK, "accessConfigs": [{"natIP": "203.0.113.7"}]},
                {"network": OTHER_NETWORK, "accessConfigs": [{"natIP": "198.51.100.9"}]},
            ],
        }
        rules = [world_open(), self.deny(destinationRanges=["198.51.100.9/32"])]
        self.assertEqual(len(na.check_world_open_ingress(rules, [node], "p1")), 1)

    def test_an_ipv4_deny_blocks_an_ipv4_only_instance_of_a_dual_stack_allow(self):
        allow = world_open(sourceRanges=["0.0.0.0/0", "::/0"], priority=1000)
        self.assertEqual(na.check_world_open_ingress([allow, self.deny()], [public_node()], "p1"), [])

    def test_the_allow_destination_ranges_must_contain_the_address(self):
        allow = world_open(destinationRanges=["198.51.100.0/24"])
        self.assertEqual(na.check_world_open_ingress([allow], [public_node()], "p1"), [])
        inside = public_node(ip="198.51.100.20")
        self.assertEqual(len(na.check_world_open_ingress([allow], [inside], "p1")), 1)

    def test_the_excerpt_names_only_the_ports_that_are_reachable(self):
        # A target-scoped DENY blocks 22 on the one instance it targets.
        allow = world_open(ports=("22", "3389"))
        deny = self.deny(ports=("22",), targetTags=["x"])
        node = public_node(tags={"items": ["x"]})
        hits = na.check_world_open_ingress([allow, deny], [node], "p1")
        self.assertEqual(len(hits), 1)
        self.assertIn("3389 (RDP)", hits[0]["excerpt"])
        self.assertNotIn("22 (SSH)", hits[0]["excerpt"])

    def test_a_staging_or_repairing_instance_is_live(self):
        for status in ("STAGING", "PROVISIONING", "REPAIRING"):
            with self.subTest(status=status):
                node = public_node(status=status)
                self.assertEqual(len(na.check_world_open_ingress([world_open()], [node], "p1")), 1)


class WorldOpenUndecidedTest(unittest.TestCase):
    def test_a_target_scoped_rule_reaching_no_visible_instance_is_undecided(self):
        rule = world_open(name="allow-ssh-autopilot", targetTags=["gk3-pool"])
        hits, undecided = na.world_open_ingress([rule], [public_node()], "p1")
        self.assertEqual(hits, [])
        self.assertEqual(undecided, ["allow-ssh-autopilot"])

    def test_a_target_whose_instances_have_no_external_ip_is_not_undecided(self):
        """The audit sees the tagged instance, so the rule is decided: nothing
        on the internet can dial an instance with no external IP."""
        rule = world_open(name="db-open", ports=("5432",), targetTags=["db"])
        vm = {"name": "db-1", "tags": {"items": ["db"]}, "networkInterfaces": [{"network": NETWORK}]}
        hits, undecided = na.world_open_ingress([rule], [vm], "p1")
        self.assertEqual((hits, undecided), ([], []))

    def test_an_unscoped_rule_reaching_nothing_is_not_undecided(self):
        hits, undecided = na.world_open_ingress([world_open()], [], "p1")
        self.assertEqual((hits, undecided), ([], []))

    def test_the_project_target_names_an_undecided_rule_in_limitations(self):
        answers = project_answers(**{
            "firewall-rules list": [world_open(name="allow-ssh-autopilot", targetTags=["gk3-pool"])],
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        self.assertIn("allow-ssh-autopilot", entry["limitations"])
        self.assertIn("confirm by hand", entry["limitations"])


class SharedVpcFirewallTest(unittest.TestCase):
    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)
        self.addCleanup(networking_audit.FIREWALL_READS.clear)

    def test_a_host_project_rule_reaches_a_service_project_vm(self):
        """The rule lives in the host project and the external-IP VM in a
        service project on the host's network: measured against its own
        project's instances alone, the host never fires."""
        rule = dict(world_open(name="host-allow-ssh"), network=HOST_NETWORK)
        vm = public_node(name="svc-vm", network=HOST_NETWORK)
        per_project = {
            "host": project_answers(**{"firewall-rules list": [rule]}),
            "svc": project_answers(**{"instances list": [vm]}),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        by_name = {e["name"]: e for e in manifest["clusters"]}
        objects = [c["object"] for c in by_name["project/host"]["candidates"]]
        self.assertEqual(objects, ["FirewallRule/host-allow-ssh"])
        self.assertIn("svc-vm", by_name["project/host"]["candidates"][0]["excerpt"])
        command = by_name["project/host"]["candidates"][0]["command"]
        self.assertIn("gcloud compute firewall-rules list --project=host", command)
        self.assertIn("gcloud compute instances list --project=svc", command)


class FleetInstancesUnreadTest(unittest.TestCase):
    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)
        self.addCleanup(networking_audit.FIREWALL_READS.clear)

    def test_a_failed_instance_read_in_another_project_is_named_on_the_host(self):
        """The host's rules are measured against the fleet's instances. A
        service project whose `instances list` failed is missing from that
        list, so the host's verdict names it rather than read clean."""
        rule = dict(world_open(name="host-allow-ssh"), network=HOST_NETWORK)
        per_project = {
            "host": project_answers(**{"firewall-rules list": [rule]}),
            "svc": project_answers(**{"instances list": (1, "ERROR: deadline exceeded")}),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        host = {e["name"]: e for e in manifest["clusters"]}["project/host"]
        self.assertEqual(host["candidates"], [])
        self.assertIn("without the instances of 1 other project(s)", host["limitations"])
        self.assertIn("svc", host["limitations"])

    def test_a_failed_firewall_read_in_another_project_is_named_with_the_right_cause(self):
        rule = dict(world_open(name="host-allow-ssh"), network=HOST_NETWORK)
        per_project = {
            "host": project_answers(**{"firewall-rules list": [rule]}),
            "svc": project_answers(**{"firewall-rules list": (1, "ERROR: PERMISSION_DENIED")}),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        host = {e["name"]: e for e in manifest["clusters"]}["project/host"]
        self.assertIn("whose firewall or instance reads failed: svc", host["limitations"])
        self.assertNotIn("because their `instances list` read failed", host["limitations"])

    def test_one_run_lists_each_project_s_instances_once(self):
        calls = []
        per_project = {"p1": project_answers(), "p2": project_answers()}
        with patch.object(networking_audit, "get_target_projects", return_value=["p1", "p2"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project, calls)), \
                patch("sys.stderr", new_callable=io.StringIO):
            networking_audit.collect_fleet()
        for project in ("p1", "p2"):
            reads = [c for c in calls if c[2:4] == ["instances", "list"] and f"--project={project}" in c]
            self.assertEqual(len(reads), 1, project)


class ForwardingRulesUnreadTest(unittest.TestCase):
    """The firewall check uses the `forwarding-rules list` read for its
    load-balancer path. When that read fails, the check says so."""

    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)
        self.addCleanup(networking_audit.FIREWALL_READS.clear)

    def manifest(self, per_project, projects):
        with patch.object(networking_audit, "get_target_projects", return_value=projects), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            return {e["name"]: e for e in networking_audit.collect_fleet()["clusters"]}

    def test_a_failed_forwarding_read_names_the_unmeasured_load_balancer_path(self):
        per_project = {
            "p1": project_answers(**{
                "firewall-rules list": [gke_lb_rule()],
                "forwarding-rules list": (1, "ERROR: deadline exceeded"),
            }),
        }
        target = self.manifest(per_project, ["p1"])["project/p1"]
        self.assertIn(networking_audit.FORWARDING_UNREAD_LIMITATION, target["limitations"])
        self.assertIn("firewall-world-open-ingress", [c["check"] for c in target["commands"]])

    def test_a_passed_forwarding_read_is_part_of_the_firewall_record(self):
        target = self.manifest({"p1": project_answers()}, ["p1"])["project/p1"]
        record = next(c for c in target["commands"] if c["check"] == "firewall-world-open-ingress")
        self.assertIn("gcloud compute forwarding-rules list --project=p1 --format=json", record["command"])
        self.assertNotIn("limitations", target)

    def test_a_load_balancer_hit_names_the_forwarding_read(self):
        node = dict(private_node(), selfLink="https://x/projects/p1/zones/us-central1-a/instances/node-1")
        per_project = {
            "p1": project_answers(**{
                "firewall-rules list": [gke_lb_rule()],
                "instances list": [node],
                "forwarding-rules list": [passthrough()],
            }),
        }
        target = self.manifest(per_project, ["p1"])["project/p1"]
        hit = next(c for c in target["candidates"] if c["check"] == "firewall-world-open-ingress")
        self.assertIn("gcloud compute forwarding-rules list --project=p1 --format=json", hit["command"])

    def test_another_project_s_failed_forwarding_read_is_named_on_the_host(self):
        rule = dict(world_open(name="host-allow-ssh"), network=HOST_NETWORK)
        per_project = {
            "host": project_answers(**{"firewall-rules list": [rule]}),
            "svc": project_answers(**{
                "forwarding-rules list": (1, "ERROR: deadline exceeded"),
            }),
        }
        host = self.manifest(per_project, ["host", "svc"])["project/host"]
        self.assertIn("without the forwarding rules of 1 other project(s)", host["limitations"])
        self.assertIn("svc", host["limitations"])


class NonProductionTokenTest(unittest.TestCase):
    def test_a_token_match_not_a_substring_match(self):
        for name in ("device-gateway", "payments-latest", "backstage-portal", "qatar-checkout", "contest-api"):
            with self.subTest(name):
                self.assertFalse(na._looks_non_production(name))
        for name in ("api-dev", "test-web", "staging-db", "web_qa", "api-dev2", "Sandbox.svc"):
            with self.subTest(name):
                self.assertTrue(na._looks_non_production(name))


LB_IP = "34.1.2.3"


def gke_lb_rule(ports=("5432",), **extra):
    """The allow a GKE LoadBalancer Service writes: the internet to the node
    tag, with the load balancer IP as the only destination range."""
    return world_open(
        name="k8s-fw-abc", ports=ports, targetTags=["gke-node"], destinationRanges=[f"{LB_IP}/32"], **extra
    )


def passthrough(scheme="EXTERNAL", ports=("5432",), **extra):
    fields = {
        "name": "a1b2c3",
        "IPAddress": LB_IP,
        "loadBalancingScheme": scheme,
        "IPProtocol": "TCP",
        "ports": list(ports),
        "target": "https://www.googleapis.com/compute/v1/projects/p1/regions/us-central1/targetPools/a1b2c3",
    }
    fields.update(extra)
    return fields


def private_node(name="node-1"):
    return {
        "name": name,
        "networkInterfaces": [{"network": NETWORK, "networkIP": "10.128.0.5"}],
        "tags": {"items": ["gke-node"]},
    }


class WorldOpenLoadBalancerTest(unittest.TestCase):
    """An external passthrough load balancer keeps its IP as the packet
    destination, so the backends get internet traffic with or without an
    external IP."""

    def test_a_private_backend_behind_a_passthrough_load_balancer_is_reachable(self):
        hits = na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", [passthrough()])
        self.assertEqual(len(hits), 1)
        self.assertIn(f"through load balancer a1b2c3 {LB_IP}", hits[0]["excerpt"])
        self.assertIn("5432 (PostgreSQL)", hits[0]["excerpt"])

    def test_the_excerpt_does_not_say_a_private_backend_holds_an_external_ip(self):
        excerpt = na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", [passthrough()])[0]["excerpt"]
        self.assertNotIn("hold an external IP", excerpt)
        self.assertIn(na.LOAD_BALANCER_PATH_NOTE, excerpt)

    def test_a_wide_destination_range_names_no_load_balancer(self):
        wide = {**gke_lb_rule(), "destinationRanges": ["34.0.0.0/8"]}
        self.assertEqual(na.check_world_open_ingress([wide], [private_node()], "p1", [passthrough()]), [])

    def test_a_tcp_proxy_forwarding_rule_is_not_a_passthrough_path(self):
        proxy = passthrough(target="https://www.googleapis.com/compute/v1/projects/p1/global/targetTcpProxies/x")
        self.assertEqual(na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", [proxy]), [])

    def test_a_backend_service_forwarding_rule_is_a_passthrough_path(self):
        regional = passthrough(target="", backendService="projects/p1/regions/us-central1/backendServices/b")
        self.assertEqual(len(na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", [regional])), 1)

    def test_without_the_forwarding_rule_the_private_backend_is_not_reachable(self):
        self.assertEqual(na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", []), [])

    def test_a_public_backend_is_reachable_on_the_load_balancer_ip(self):
        node = public_node(tags={"items": ["gke-node"]})
        hits = na.check_world_open_ingress([gke_lb_rule()], [node], "p1", [passthrough()])
        self.assertEqual(len(hits), 1)

    def test_a_proxy_load_balancer_is_not_a_passthrough_path(self):
        managed = passthrough(scheme="EXTERNAL_MANAGED")
        self.assertEqual(na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", [managed]), [])

    def test_the_forwarding_rule_must_carry_the_management_port(self):
        web = passthrough(ports=("443",))
        self.assertEqual(na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", [web]), [])
        everything = passthrough(ports=(), allPorts=True)
        self.assertEqual(len(na.check_world_open_ingress([gke_lb_rule()], [private_node()], "p1", [everything])), 1)


class WorldOpenAutopilotNetworkTest(unittest.TestCase):
    """The audit identity does not see GKE Autopilot nodes, and a rule without
    a target applies to every node on its network."""

    AUTOPILOT = {na._network_key(NETWORK, "p1"): {"p1/us-central1/ap-1"}}

    def test_an_untargeted_rule_on_an_autopilot_network_is_undecided(self):
        rule = world_open(name="allow-kubelet", ports=("10250",))
        hits, undecided = na.world_open_ingress([rule], [], "p1", [], self.AUTOPILOT)
        self.assertEqual(hits, [])
        self.assertEqual(undecided, ["allow-kubelet (Autopilot cluster(s) p1/us-central1/ap-1)"])

    def test_an_untargeted_rule_where_the_clusters_read_failed_is_undecided(self):
        rule = world_open(name="allow-kubelet", ports=("10250",))
        hits, undecided = na.world_open_ingress([rule], [], "p1", [], {}, ["p1"])
        self.assertEqual(hits, [])
        self.assertEqual(undecided, ["allow-kubelet (clusters read failed in p1)"])

    def test_a_failed_clusters_read_is_reported_by_the_subnet_sweep(self):
        per_project = {"p1": project_answers(**{"clusters list": (1, "PERMISSION_DENIED")})}
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            usage = networking_audit.read_subnet_usage(["p1"])
        self.assertEqual(usage["clusters_unread"], ["p1"])

    def test_an_untargeted_rule_without_an_autopilot_cluster_is_clear(self):
        rule = world_open(name="allow-kubelet", ports=("10250",))
        self.assertEqual(na.world_open_ingress([rule], [], "p1", [], {}), ([], []))

    def test_the_collector_finds_the_autopilot_network_in_its_clusters_read(self):
        cluster = {
            "name": "ap-1",
            "location": "us-central1",
            "autopilot": {"enabled": True},
            "networkConfig": {"network": "projects/p1/global/networks/default"},
        }
        per_project = {
            "p1": project_answers(**{
                "clusters list": [cluster],
                "firewall-rules list": [world_open(name="allow-kubelet", ports=("10250",))],
            }),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["p1"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        target = {e["name"]: e for e in manifest["clusters"]}["project/p1"]
        self.assertIn("allow-kubelet (Autopilot cluster(s) p1/us-central1/ap-1)", target["limitations"])


class ManagementPortsPinTest(unittest.TestCase):
    def test_the_networking_port_set_matches_the_compliance_collectors(self):
        """`collect.py` checks LoadBalancer Services against the same ports; a
        port admitted on one side only is a rule reported daily for a Service
        the other side leaves open."""
        import importlib.util

        path = os.path.join(os.path.dirname(__file__), "..", "..", "fleet-audit", "scripts", "collect.py")
        spec = importlib.util.spec_from_file_location("collect_for_pin", path)
        collect = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(collect)
        self.assertEqual(set(na.MANAGEMENT_PORTS), set(collect._WORLD_OPEN_LB_PORTS))


class ProjectTargetTest(unittest.TestCase):
    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)

    def collect(self, calls=None, **answers):
        with patch.object(networking_audit, "run_cmd",
                          side_effect=fake_run_cmd({"p1": project_answers(**answers)}, calls)), \
                patch("sys.stderr", new_callable=io.StringIO):
            return networking_audit.collect_project_target("p1")

    def test_a_quiet_project_records_all_seven_checks_as_run(self):
        entry = self.collect()
        self.assertEqual(entry["name"], "project/p1")
        self.assertEqual(entry["outcome"], "collected")
        self.assertEqual([c["check"] for c in entry["commands"]], PROJECT_SLUGS)
        self.assertEqual(entry["candidates"], [])
        self.assertEqual(entry["checks_not_applicable"], [])
        for command in entry["commands"]:
            self.assertEqual(command["rc"], 0)
            self.assertRegex(command["output_sha256"], r"^[0-9a-f]{64}$")

    def test_each_dynamic_gateway_is_read_by_name(self):
        calls = []
        mapping = [{"instanceName": "busy-vm", "interfaceNatMappings": [{"numTotalNatPorts": 4000}]}]
        entry = self.collect(calls, **{"routers list": [dynamic_router()], "get-nat-mapping-info": mapping})
        reads = [" ".join(c) for c in calls if "get-nat-mapping-info" in c]
        self.assertEqual(len(reads), 1)
        self.assertIn("--nat-name=nat-gw", reads[0])
        self.assertIn("--region=us-central1", reads[0])
        candidate = entry["candidates"][0]
        self.assertEqual(candidate["object"], "Router/us-central1/nat-router")
        self.assertIn("busy-vm using 4000/4096", candidate["excerpt"])
        # The router's own reads, not every router's.
        self.assertIn("gcloud compute routers get-status nat-router", candidate["command"])
        self.assertIn("--nat-name=nat-gw", candidate["command"])

    def test_a_static_gateway_is_not_read_for_its_mapping(self):
        calls = []
        router = dynamic_router()
        router["nats"][0]["enableDynamicPortAllocation"] = False
        self.collect(calls, **{"routers list": [router]})
        self.assertFalse([c for c in calls if "get-nat-mapping-info" in c])
        self.assertTrue([c for c in calls if "get-status" in c])

    def test_a_router_without_nats_is_not_read_further(self):
        calls = []
        self.collect(calls, **{"routers list": [{"name": "bgp-only", "region": "regions/us-central1"}]})
        self.assertFalse([c for c in calls if "get-status" in c])

    def test_a_failed_read_costs_only_its_own_check(self):
        entry = self.collect(**{"networks list": (1, "PERMISSION_DENIED compute.networks.list")})
        self.assertEqual(entry["outcome"], "collected")
        self.assertEqual(unevaluated_slugs(entry), ["mtu-packet-fragmentation"])
        self.assertIn("PERMISSION_DENIED", entry["checks_unevaluated"][0]["reason"])
        self.assertIn("mtu-packet-fragmentation could not be evaluated", entry["limitations"])
        self.assertNotIn("mtu-packet-fragmentation", [c["check"] for c in entry["commands"]])

    def test_a_nat_read_failure_keeps_the_other_checks_and_their_findings(self):
        entry = self.collect(**{
            "routers list": [dynamic_router()],
            "get-status": (1, "DEADLINE_EXCEEDED"),
            "firewall-rules list": [world_open()],
            "instances list": [public_node()],
            "forwarding-rules list": [{
                "name": "psc-ep-1",
                "target": "projects/p1/regions/us-central1/serviceAttachments/sa-1",
                "pscConnectionStatus": "REJECTED",
            }],
        })
        self.assertEqual(entry["outcome"], "collected")
        self.assertEqual(unevaluated_slugs(entry), ["cloud-nat-exhaustion"])
        self.assertEqual(
            [c["check"] for c in entry["commands"]],
            ["psc-routing-deadlock", "mtu-packet-fragmentation", "cloud-armor-false-positive",
             "firewall-world-open-ingress", "missing-nodelocal-dnscache", "firewall-health-check-shadowed",
             "firewall-default-deny-missing-gke-rules"],
        )
        self.assertEqual(
            sorted(c["check"] for c in entry["candidates"]),
            ["firewall-world-open-ingress", "psc-routing-deadlock"],
        )

    def test_a_firewall_read_failure_lists_only_the_two_firewall_checks(self):
        """All three firewall checks read `firewall-rules list`; a failed read
        costs them and nothing else."""
        entry = self.collect(**{"firewall-rules list": (1, "PERMISSION_DENIED compute.firewalls.list")})
        self.assertEqual(
            unevaluated_slugs(entry),
            [
                "firewall-world-open-ingress",
                "firewall-health-check-shadowed",
                "firewall-default-deny-missing-gke-rules",
            ],
        )
        self.assertEqual(len(entry["commands"]), 5)

    def test_a_get_status_that_is_not_an_object_costs_the_nat_check(self):
        entry = self.collect(**{"routers list": [dynamic_router()], "get-status": []})
        self.assertEqual(unevaluated_slugs(entry), ["cloud-nat-exhaustion"])
        self.assertIn("returned list", entry["checks_unevaluated"][0]["reason"])

    def test_a_nat_mapping_that_is_not_a_list_costs_the_nat_check(self):
        mapping = {"n": {"result": [{"instanceName": "busy-vm", "interfaceNatMappings": [{"numTotalNatPorts": 4000}]}]}}
        entry = self.collect(**{"routers list": [dynamic_router()], "get-nat-mapping-info": mapping})
        self.assertEqual(unevaluated_slugs(entry), ["cloud-nat-exhaustion"])
        self.assertIn("returned dict", entry["checks_unevaluated"][0]["reason"])

    def test_every_read_failing_gates_the_target(self):
        entry = self.collect(**{phrase: (1, "PERMISSION_DENIED") for phrase in (
            "routers list", "forwarding-rules list", "networks list", "security-policies list",
            "firewall-rules list", "clusters list")})
        self.assertEqual(entry["outcome"], "gate-failed")
        self.assertIn("cloud-nat-exhaustion", entry["error"])
        self.assertNotIn("commands", entry)

    def test_each_candidate_names_the_reads_that_produced_it(self):
        entry = self.collect(**{
            "firewall-rules list": [world_open()],
            "instances list": [public_node()],
            "forwarding-rules list": [{
                "name": "psc-ep-1",
                "target": "projects/p1/regions/us-central1/serviceAttachments/sa-1",
                "pscConnectionStatus": "REJECTED",
            }],
        })
        by_check = {c["check"]: c for c in entry["candidates"]}
        self.assertEqual(by_check["psc-routing-deadlock"]["command"],
                         "gcloud compute forwarding-rules list --project=p1 --format=json")
        self.assertEqual(
            by_check["firewall-world-open-ingress"]["command"],
            "gcloud compute firewall-rules list --project=p1 --format=json && "
            "gcloud compute instances list --project=p1 "
            "'--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)'",
        )
        self.assertEqual(by_check["firewall-world-open-ingress"]["severity"], "critical")


class NodeLocalDnsCacheTest(unittest.TestCase):
    """SOP 2.7: a Standard cluster without the NodeLocal DNSCache add-on."""

    GKE_API_OFF = (
        "ERROR: (gcloud.container.clusters.list) SERVICE_DISABLED: Kubernetes Engine API has not been "
        "used in project p1 before or it is disabled."
    )

    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)

    @staticmethod
    def cluster(name, addons=None, autopilot=False):
        cluster = {"name": name, "location": "us-central1-a", "autopilot": {"enabled": autopilot}}
        if addons is not None:
            cluster["addonsConfig"] = addons
        return cluster

    def collect(self, calls=None, **answers):
        with patch.object(networking_audit, "run_cmd",
                          side_effect=fake_run_cmd({"p1": project_answers(**answers)}, calls)), \
                patch("sys.stderr", new_callable=io.StringIO):
            return networking_audit.collect_project_target("p1")

    def test_only_a_standard_cluster_without_the_add_on_is_a_hit(self):
        hits, undecided = networking_audit.check_nodelocal_dnscache([
            self.cluster("key-absent", {"networkPolicyConfig": {"disabled": True}}),
            self.cluster("turned-off", {"dnsCacheConfig": {"enabled": False}}),
            self.cluster("empty-block", {"dnsCacheConfig": {}}),
            self.cluster("turned-on", {"dnsCacheConfig": {"enabled": True}}),
            self.cluster("autopilot", {}, autopilot=True),
            self.cluster("no-add-ons-listed"),
            {**self.cluster("cloud-dns", {}), "networkConfig": {"dnsConfig": {"clusterDns": "CLOUD_DNS"}}},
            {**self.cluster("kube-dns", {}), "networkConfig": {"dnsConfig": {"clusterDns": "KUBE_DNS"}}},
        ])
        self.assertEqual(
            [hit["object"] for hit in hits],
            ["Cluster/us-central1-a/key-absent", "Cluster/us-central1-a/turned-off", "Cluster/us-central1-a/empty-block",
             "Cluster/us-central1-a/kube-dns"],
        )
        self.assertEqual(undecided, ["us-central1-a/no-add-ons-listed"])

    def test_the_project_target_files_the_cluster_and_the_read_that_shows_it(self):
        entry = self.collect(**{"clusters list": [
            self.cluster("seeded-c", {"dnsCacheConfig": {"enabled": False}}),
            self.cluster("seeded-a", {"dnsCacheConfig": {"enabled": True}}),
        ]})
        (candidate,) = entry["candidates"]
        self.assertEqual(candidate["check"], "missing-nodelocal-dnscache")
        self.assertEqual(candidate["object"], "Cluster/us-central1-a/seeded-c")
        self.assertEqual(candidate["severity"], "minor")
        self.assertIn("clusters list --project=p1", candidate["command"])
        self.assertIn("addonsConfig", candidate["command"])
        self.assertNotIn("limitations", entry)

    def test_a_project_with_the_kubernetes_engine_api_off_owes_no_add_on_check(self):
        entry = self.collect(**{"clusters list": (1, self.GKE_API_OFF)})
        self.assertEqual(entry["outcome"], "collected")
        self.assertEqual(
            [d["check"] for d in entry["checks_not_applicable"]],
            ["missing-nodelocal-dnscache", "firewall-default-deny-missing-gke-rules"],
        )
        self.assertEqual([c["check"] for c in entry["commands"]], NOT_DNS_CACHE_SLUGS)
        self.assertEqual(unevaluated_slugs(entry), [])

    def test_a_failed_clusters_read_costs_the_add_on_check_alone(self):
        entry = self.collect(**{"clusters list": (1, "PERMISSION_DENIED container.clusters.list")})
        self.assertEqual(
            unevaluated_slugs(entry),
            ["missing-nodelocal-dnscache", "firewall-default-deny-missing-gke-rules"],
        )
        self.assertEqual([c["check"] for c in entry["commands"]], NOT_DNS_CACHE_SLUGS)
        self.assertIn("missing-nodelocal-dnscache could not be evaluated", entry["limitations"])
        self.assertIn("firewall-default-deny-missing-gke-rules could not be evaluated", entry["limitations"])

    def test_a_partial_listing_and_a_cluster_with_no_add_ons_are_limitations(self):
        warning = "WARNING: The following zones did not respond: us-east1-b. List results may be incomplete."
        entry = self.collect(**{"clusters list": Warned([self.cluster("bare"), self.cluster("other")], warning)})
        self.assertEqual(entry["candidates"], [])
        self.assertIn("Cluster add-ons partially read", entry["limitations"])
        self.assertIn(
            "missing-nodelocal-dnscache was not decided for us-central1-a/bare, us-central1-a/other:",
            entry["limitations"],
        )

    def test_a_cluster_the_declared_scope_excludes_is_not_judged(self):
        scope = networking_audit.declared_scope
        excluded = {("p1", "us-central1-a", "left-out"), ("p1", "us-central1-a", "left-out-bare")}
        with patch.object(scope, "excluded_clusters", excluded), patch.object(scope, "dropped", {}):
            entry = self.collect(**{"clusters list": [
                self.cluster("left-out", {}), self.cluster("left-out-bare"),
                self.cluster("kept", {}), self.cluster("kept-bare"),
            ]})
        # An excluded cluster is neither a finding nor an undecided name.
        self.assertEqual([c["object"] for c in entry["candidates"]], ["Cluster/us-central1-a/kept"])
        self.assertIn("us-central1-a/kept-bare", entry["limitations"])
        self.assertNotIn("left-out", entry["limitations"])

    def test_the_fleet_run_lists_each_projects_clusters_once(self):
        calls = []
        answers = project_answers(**{"clusters list": [self.cluster("seeded-c", {})]})
        with patch.object(networking_audit, "get_target_projects", return_value=["p1"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers}, calls)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        self.assertEqual(len([cmd for cmd in calls if cmd[1:4] == ["container", "clusters", "list"]]), 1)
        target = {e["name"]: e for e in manifest["clusters"]}["project/p1"]
        self.assertEqual([c["object"] for c in target["candidates"]], ["Cluster/us-central1-a/seeded-c"])


def unevaluated_slugs(entry):
    return [e["check"] for e in entry.get("checks_unevaluated") or []]


class FirewallReadNarrowingTest(unittest.TestCase):
    def test_a_stopped_instance_with_a_static_ip_is_not_reachable(self):
        stopped = public_node(name="stopped-vm", status="TERMINATED")
        running = public_node(name="running-vm", ip="203.0.113.8", status="RUNNING")
        hits = na.check_world_open_ingress([world_open()], [stopped, running], "p1")
        self.assertEqual(len(hits), 1)
        self.assertIn("running-vm", hits[0]["excerpt"])
        self.assertNotIn("stopped-vm", hits[0]["excerpt"])
        self.assertEqual(na.check_world_open_ingress([world_open()], [stopped], "p1"), [])

    def test_the_excerpt_names_the_policy_blind_spot(self):
        hit = na.check_world_open_ingress([world_open()], [public_node()], "p1")[0]
        self.assertIn("network firewall rules only; firewall policies were not read", hit["excerpt"])

    def test_the_instance_read_is_narrowed_to_the_fields_used(self):
        argv = networking_audit.project_commands("p1")["instances"]
        self.assertEqual(argv[-1], "--format=json(name,selfLink,zone,status,networkInterfaces,tags,serviceAccounts)")

    def test_the_project_list_reads_are_projected_to_the_fields_their_checks_read(self):
        """Four of the project reads are projected so a large project's list
        stays under the credential proxy's output cap; forwarding and firewall
        rules stay whole because the open-ingress check walks most of their
        fields. A read put back on `--format=json` ships unobserved otherwise:
        the suite's fakes answer by substring whatever the format argument."""
        commands = networking_audit.project_commands("p1")
        self.assertEqual(
            {
                "routers": "--format=json(name,region,network,nats)",
                "networks": "--format=json(name,selfLink,mtu,peerings)",
                "security_policies": "--format=json(name,rules)",
                "backend_services": "--format=json(name,network,securityPolicy)",
                "forwarding_rules": "--format=json",
                "firewall_rules": "--format=json",
            },
            {role: argv[-1] for role, argv in commands.items() if role != "instances"},
        )


class SlugReadsTest(unittest.TestCase):
    def test_the_digest_is_the_concatenations_and_no_body_is_kept(self):
        reads = networking_audit.SlugReads()
        bodies = ["a" * 5000, "b" * 7000]
        for i, body in enumerate(bodies):
            reads.add(f"cmd-{i}", body, 0.5)
        self.assertEqual(reads.hexdigest(), hashlib.sha256("".join(bodies).encode()).hexdigest())
        self.assertEqual(reads.commands, ["cmd-0", "cmd-1"])
        self.assertEqual(reads.duration_s, 1.0)
        self.assertNotIn("a" * 5000, repr(vars(reads)))

    def test_a_long_join_is_clipped_at_a_boundary_and_counts_the_rest(self):
        parts = [f"gcloud compute routers get-status r{i} --region=us-central1 --project=p1" for i in range(60)]
        joined = networking_audit.joined_command(parts)
        self.assertLessEqual(len(joined), networking_audit.MAX_COMMAND_CHARS)
        self.assertRegex(joined, r"# and \d+ more read\(s\) of the same shape$")


class NothingCollectedTest(unittest.TestCase):
    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)

    def fleet(self, run, projects=("p1",)):
        with patch.object(networking_audit, "get_target_projects", return_value=list(projects)), \
                patch.object(networking_audit, "run_cmd", side_effect=run), \
                patch("sys.stderr", new_callable=io.StringIO):
            return networking_audit.collect_fleet()

    def test_a_run_that_read_no_target_carries_a_top_level_error(self):
        denied = {phrase: (1, "PERMISSION_DENIED") for phrase in project_answers()}
        manifest = self.fleet(fake_run_cmd({"p1": denied}))
        self.assertIn("no target could be read", manifest["error"])
        self.assertFalse([e for e in manifest["clusters"] if e["outcome"] == "collected"])

    def test_a_run_with_a_collected_target_has_no_error(self):
        manifest = self.fleet(fake_run_cmd({"p1": project_answers()}))
        self.assertNotIn("error", manifest)

    def test_an_api_off_project_is_named_as_the_cause(self):
        def run(cmd, *args, **kwargs):
            return (1, "", "ERROR: Compute Engine API has not been used in project p1 before. SERVICE_DISABLED")
        manifest = self.fleet(run)
        self.assertEqual(manifest["clusters"], [])
        self.assertIn("the Compute Engine API is off in p1", manifest["error"])


class ReadsPassCommandPolicyTest(unittest.TestCase):
    def test_every_project_level_read_passes_command_policy(self):
        sys.path.insert(0, PLATFORM_SCRIPTS)
        self.addCleanup(sys.path.remove, PLATFORM_SCRIPTS)
        import command_policy

        project = "p" * 30
        argvs = [
            *networking_audit.project_commands(project).values(),
            networking_audit.router_commands(project, "nat-router", "us-central1"),
            networking_audit.router_commands(project, "nat-router", "us-central1", "nat-gw"),
        ]
        for argv in argvs:
            decision = command_policy.evaluate(argv)
            self.assertTrue(decision.allowed, f"{argv}: {decision}")


class ManifestComposesWithAuditReportTest(unittest.TestCase):
    """The document SOP §2 tells the worker to write from the manifest passes
    `validate_findings` and `cross_check_manifest`."""

    def setUp(self):
        sys.path.insert(0, FLEET_AUDIT_SCRIPTS)
        self.addCleanup(sys.path.remove, FLEET_AUDIT_SCRIPTS)
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)

    def document(self, manifest):
        clusters, skipped, findings = [], [], []
        for entry in manifest["clusters"]:
            if entry["outcome"] != "collected":
                skipped.append({"cluster": entry["name"], "reason": entry["error"]})
                continue
            na_slugs = {d["check"] for d in entry["checks_not_applicable"]}
            target = {
                "name": entry["name"],
                "location": entry["location"],
                "project": entry["project"],
                "checks_run": [{"check": c["check"], "command": c["command"]}
                               for c in entry["commands"] if c["check"] not in na_slugs],
                "checks_not_applicable": entry["checks_not_applicable"],
            }
            if entry.get("limitations"):
                target["limitations"] = entry["limitations"]
            clusters.append(target)
            for candidate in entry["candidates"]:
                findings.append({
                    "check": candidate["check"],
                    "severity": candidate["severity"],
                    "title": f"{candidate['check']} on {candidate['object']}",
                    "cluster": entry["name"],
                    "namespace": candidate["namespace"],
                    "object": candidate["object"],
                    "impact": candidate["impact"],
                    "evidence": {"command": candidate["command"], "excerpt": candidate["excerpt"]},
                    "recommendation": {"action": "Fix it in Terraform.", "rationale": "Because.", "risk": "Low."},
                    "remediation": {"kind": "manual"},
                })
        return {"audit": "gcp-networking-fabric-audit",
                "scope": {"clusters": clusters, "skipped": skipped}, "findings": findings}

    def test_a_collected_fleet_validates_and_cross_checks(self):
        import audit_report

        small = SUBNET_LINK.format("small")
        answers = project_answers(**{
            "subnets list": [subnet("small", "10.0.0.0/29")],
            "instances list": [
                {"name": f"vm-{i}", "networkInterfaces": [{"networkIP": f"10.0.0.{i}", "subnetwork": small}]}
                for i in (2, 3, 4)
            ],
            "firewall-rules list": [world_open(network="https://www.googleapis.com/compute/v1/projects/p1/global/networks/default")],
        })
        answers["instances list"].append(public_node())
        with patch.object(networking_audit, "get_target_projects", return_value=["p1"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        names = sorted(e["name"] for e in manifest["clusters"])
        self.assertEqual(names, ["p1/us-central1/small", "project/p1"])
        doc = json.loads(json.dumps(self.document(manifest)))
        self.assertEqual(sorted(f["object"] for f in doc["findings"]), ["FirewallRule/allow-ssh", "Subnet/small"])
        audit_report.validate_findings(doc, "gcp-networking-fabric-audit")
        audit_report.cross_check_manifest(doc, manifest)
        self.assertEqual(audit_report.coverage_gaps(doc), [])

    def test_the_add_on_check_validates_as_a_finding_and_as_not_applicable(self):
        import audit_report

        off = [{"name": "seeded-c", "location": "us-central1-a", "addonsConfig": {}}]
        for answer, objects, not_applicable in (
            (off, ["Cluster/us-central1-a/seeded-c"], []),
            (
                (1, NodeLocalDnsCacheTest.GKE_API_OFF),
                [],
                ["missing-nodelocal-dnscache", "firewall-default-deny-missing-gke-rules"],
            ),
        ):
            with self.subTest(not_applicable=not_applicable):
                answers = project_answers(**{"clusters list": answer})
                with patch.object(networking_audit, "get_target_projects", return_value=["p1"]), \
                        patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                        patch("sys.stderr", new_callable=io.StringIO):
                    manifest = networking_audit.collect_fleet(check=networking_audit.PROJECT_CHECKS_CHOICE)
                doc = json.loads(json.dumps(self.document(manifest)))
                self.assertEqual([f["object"] for f in doc["findings"]], objects)
                (target,) = doc["scope"]["clusters"]
                self.assertEqual([d["check"] for d in target["checks_not_applicable"]], not_applicable)
                audit_report.validate_findings(doc, "gcp-networking-fabric-audit")
                audit_report.cross_check_manifest(doc, manifest)

    def test_the_roster_is_partitioned_by_target_kind(self):
        import audit_report

        self.assertEqual(audit_report.audit_target_checks("gcp-networking-fabric-audit", "p1/us-central1/small"),
                         ("subnet-ip-exhaustion",))
        self.assertEqual(list(audit_report.audit_target_checks("gcp-networking-fabric-audit", "project/p1")),
                         PROJECT_SLUGS)



class IncompleteListingTest(unittest.TestCase):
    """A gcloud list that exits 0 but warns that it may be incomplete is a
    partial read for the subnet sweep.

    gcloud exits 0 when some regions or zones do not respond and names them on
    stderr. A subnet that the listing did not return, or a VM, address or
    forwarding rule in a measured subnet, can be in the part it did not read.
    """

    AUDIT = "gcp-networking-fabric-audit"
    INCOMPLETE = "WARNING: The following regions did not respond: us-east1. List results may be incomplete."
    USAGE_READS = ("instances list", "addresses list", "forwarding-rules list")

    def setUp(self):
        sys.path.insert(0, FLEET_AUDIT_SCRIPTS)
        self.addCleanup(sys.path.remove, FLEET_AUDIT_SCRIPTS)
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)

    def fleet(self, per_project):
        with patch.object(networking_audit, "get_target_projects", return_value=list(per_project)), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        return manifest, {e["name"]: e for e in manifest["clusters"]}

    def gaps(self, manifest):
        import audit_report

        doc = audit_report.draft_findings(manifest, self.AUDIT)
        audit_report.validate_findings(doc, self.AUDIT)
        audit_report.cross_check_manifest(doc, manifest)
        return audit_report.coverage_gaps(doc)

    def test_a_partial_subnet_list_names_the_warning_on_the_subnets_it_listed(self):
        answers = project_answers(**{"subnets list": Warned([subnet("small", "10.0.0.0/24")], self.INCOMPLETE)})
        manifest, by_name = self.fleet({"p1": answers})
        limitations = by_name["p1/us-central1/small"]["limitations"]
        self.assertIn("subnets partially read: `gcloud compute networks subnets list --project=p1", limitations)
        self.assertIn("did not respond: us-east1", limitations)
        self.assertTrue(any("did not respond: us-east1" in gap for gap in self.gaps(manifest)))

    def test_a_partial_subnet_list_with_no_countable_subnet_is_skipped(self):
        # Another project has a measured subnet, so the run has subnet
        # targets and only the skipped row says that p1 was not read in full.
        manifest, by_name = self.fleet({
            "p1": project_answers(**{"subnets list": Warned([], self.INCOMPLETE)}),
            "p2": project_answers(**{"subnets list": [subnet("small", "10.0.0.0/24", project="p2")]}),
        })
        row = by_name["p1/UNENUMERATED_SUBNETS"]
        self.assertEqual(row["outcome"], networking_audit.OUTCOME_GATE_FAILED)
        self.assertIn("did not respond: us-east1", row["error"])
        gaps = self.gaps(manifest)
        self.assertTrue(any("p1/UNENUMERATED_SUBNETS" in gap for gap in gaps), gaps)

    def test_a_partial_usage_read_names_the_warning_on_the_projects_subnets(self):
        for phrase in self.USAGE_READS:
            with self.subTest(read=phrase):
                networking_audit.PROJECT_NUMBERS.clear()
                answers = project_answers(**{"subnets list": [subnet("small", "10.0.0.0/24")],
                                             phrase: Warned([], self.INCOMPLETE)})
                manifest, by_name = self.fleet({"p1": answers})
                limitations = by_name["p1/us-central1/small"]["limitations"]
                self.assertIn("partially read", limitations)
                self.assertIn("primary-range use can be undercounted", limitations)
                gaps = self.gaps(manifest)
                self.assertTrue(any("did not respond: us-east1" in gap for gap in gaps), gaps)

    def test_a_read_with_an_unrelated_warning_is_a_full_read(self):
        for phrase in ("subnets list", *self.USAGE_READS):
            with self.subTest(read=phrase):
                networking_audit.PROJECT_NUMBERS.clear()
                listing = [subnet("small", "10.0.0.0/24")]
                answers = project_answers(**{"subnets list": listing})
                answers[phrase] = Warned(listing if phrase == "subnets list" else [], "WARNING: some unrelated notice")
                manifest, by_name = self.fleet({"p1": answers})
                self.assertNotIn("limitations", by_name["p1/us-central1/small"])
                self.assertEqual(self.gaps(manifest), [])


class DeclaredScopeFromTheToolTest(unittest.TestCase):
    """The declared scope the agent carries from the platform_control fleet_scope
    tool (`--scope-projects`, `--scope-unread`) is the sweep: nothing is listed,
    an unread declared project is the one note, and without the flags the
    listing runs as before."""

    ENV = {networking_audit.MONITORED_PROJECTS_ENV: "", "GCP_PROJECT_ID": "ops-mgmt", "GKE_PROJECT_ID": "", "PROJECT_ID": ""}

    def setUp(self):
        # The variable half of the operator's answer, per test as well as at
        # import; the file half is pointed at a path that does not exist above.
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)
        networking_audit.declared_scope.set(None, None)

    def tearDown(self):
        os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)
        networking_audit.declared_scope.set(None, None)

    def test_the_declared_scope_is_swept_and_nothing_is_listed(self):
        notes: list[str] = []
        networking_audit.declared_scope.set("payments-prod,ops-mgmt", "payments-staging=denied")
        with mock.patch.dict(os.environ, self.ENV), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing should be listed"))):
            self.assertEqual(networking_audit.get_target_projects(None, notes), ["ops-mgmt", "payments-prod"])
        self.assertEqual(len(notes), 1)
        self.assertIn("payments-staging (denied)", notes[0])

    def test_every_declared_project_read_leaves_no_note(self):
        notes: list[str] = []
        networking_audit.declared_scope.set("ops-mgmt", "")
        with mock.patch.dict(os.environ, self.ENV), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (1, "", "")):
            self.assertEqual(networking_audit.get_target_projects(None, notes), ["ops-mgmt"])
        self.assertEqual(notes, [])

    def test_without_the_flags_the_listing_runs_as_before(self):
        def fake(cmd, **kwargs):
            if "projects" in cmd and "list" in cmd:
                return (0, "ops-mgmt\nother\n", "")
            return (0, "ops-mgmt\n", "")
        networking_audit.declared_scope.set(None, None)
        with mock.patch.dict(os.environ, self.ENV), mock.patch.object(networking_audit, "run_cmd", side_effect=fake):
            self.assertEqual(networking_audit.get_target_projects(None, []), ["ops-mgmt", "other"])

    def test_the_passed_scope_outranks_a_monitored_projects_variable(self):
        # An operator's MONITORED_PROJECT_IDS narrows a listing; a scope the SOP
        # passed from the fleet_scope tool is the whole scope, env or no env.
        networking_audit.declared_scope.set("ops-mgmt", None)
        with mock.patch.dict(os.environ, {**self.ENV, networking_audit.MONITORED_PROJECTS_ENV: "acme-only"}), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (1, "", "")):
            self.assertEqual(networking_audit.get_target_projects(None, []), ["ops-mgmt"])

    def test_a_project_id_outside_the_declared_scope_is_refused(self):
        errors: list[str] = []
        networking_audit.declared_scope.set("ops-mgmt,payments-prod", None)
        with mock.patch.dict(os.environ, self.ENV), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (1, "", "")):
            self.assertEqual(networking_audit.get_target_projects("payments-prod", errors), ["payments-prod"])
            self.assertEqual(networking_audit.get_target_projects("acme-only", errors), [])
        self.assertTrue(any("declared scope does not list" in e for e in errors))

    def test_a_project_id_without_the_flags_on_a_scoped_sandbox_is_refused_before_any_read(self):
        errors: list[str] = []
        with mock.patch.dict(os.environ, {**self.ENV, "KUBEAGENTS_SCOPE_DECLARED": "true"}), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing may be read"))):
            networking_audit.declared_scope.set(None, None)
            self.assertEqual(networking_audit.get_target_projects("123456789012", errors), [])
        self.assertIn("got no collector_args", errors[0])

    def test_a_project_number_whose_describe_fails_is_reported_as_unresolved_not_outside(self):
        errors: list[str] = []
        networking_audit.declared_scope.set("ops-mgmt", None)
        with mock.patch.dict(os.environ, self.ENV), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (1, "", "denied")):
            self.assertEqual(networking_audit.get_target_projects("123456789012", errors), [])
        self.assertTrue(any("could not be resolved" in e for e in errors), errors)
        self.assertFalse(any("declared scope does not list" in e for e in errors), errors)

    def test_the_top_level_error_carries_every_listing_reason(self):
        # A numeric --project-id whose describe fails records two reasons; the
        # one with the remedy must not sit only in a gate-failed row.
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "manifest.json")
            networking_audit.declared_scope.set("ops-mgmt", None)
            with mock.patch.dict(os.environ, self.ENV), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (1, "", "denied")):
                rc = networking_audit.main(["--project-id", "123456789012", "--scope-projects", "ops-mgmt", "--output", out])
            self.assertEqual(rc, 1)
            with open(out, encoding="utf-8") as f:
                manifest = json.load(f)
            self.assertIn("could not resolve", manifest["error"])

    def test_a_flagless_run_on_a_scoped_sandbox_exits_non_zero_with_a_top_level_error(self):
        # As the other collectors: a declared scope with nothing to sweep is a
        # failed run naming the tool, not the generic "no project resolved" row
        # that prescribes the listing, and not a manifest `finish` would take.
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "manifest.json")
            with mock.patch.dict(os.environ, {**self.ENV, "KUBEAGENTS_SCOPE_DECLARED": "true"}), \
                    mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing should be listed"))):
                networking_audit.declared_scope.set(None, None)
                rc = networking_audit.main(["--output", out])
            self.assertEqual(rc, 1)
            with open(out, encoding="utf-8") as f:
                manifest = json.load(f)
            self.assertIn("fleet_scope", manifest["error"])
            self.assertNotIn("MONITORED_PROJECT_IDS", manifest["error"])
            self.assertEqual([e["name"] for e in manifest["clusters"]], [f"{networking_audit.PROJECT_TARGET_PREFIX}{networking_audit.UNENUMERATED_PROJECTS}"])
            self.assertIn(networking_audit.UNENUMERATED_TAIL, manifest["clusters"][0]["error"], "a run that was not the declared sweep does not claim the fleet is fully accounted for")

    def test_without_a_declared_scope_an_unresolved_project_number_proceeds_as_before(self):
        # The refusal of an unresolved number belongs to the declared-scope
        # case alone; a checkout or an install with no scope keeps main's
        # behaviour, the raw number with the describe failure recorded.
        notes: list[str] = []
        networking_audit.declared_scope.set(None, None)
        with mock.patch.dict(os.environ, self.ENV), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (1, "", "denied")):
            self.assertEqual(networking_audit.get_target_projects("123456789012", notes), ["123456789012"])
        self.assertFalse(any("could not resolve" in n for n in notes), notes)

    def test_main_hands_the_flags_to_the_resolver(self):
        # The wiring the SOP relies on: the three flags main parses reach the
        # holder the resolver reads, before anything else runs.
        with mock.patch.object(networking_audit.declared_scope, "set", side_effect=SystemExit(0)) as handed, self.assertRaises(SystemExit):
            networking_audit.main(["--scope-projects", "ops-mgmt,payments-prod", "--scope-unread", "payments-staging=denied", "--scope-exclude-clusters", "ops-mgmt/us-central1/lane-b"])
        handed.assert_called_once_with("ops-mgmt,payments-prod", "payments-staging=denied", "ops-mgmt/us-central1/lane-b")

    def test_a_declared_scope_with_nothing_readable_sweeps_nothing_and_lists_nothing(self):
        # `--scope-unread` alone (what collector_args carries when no declared
        # project was readable) is a boundary with nothing inside it: the run
        # reports that and must not widen to MONITORED_PROJECT_IDS or the listing.
        errors: list[str] = []
        networking_audit.declared_scope.set(None, "payments-staging=denied")
        with mock.patch.dict(os.environ, {**self.ENV, networking_audit.MONITORED_PROJECTS_ENV: "acme-only"}), mock.patch.object(networking_audit, "run_cmd", side_effect=lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing should be listed"))):
            self.assertEqual(networking_audit.get_target_projects(None, errors), [])
        self.assertEqual(len(errors), 1)
        self.assertIn("no project this install could read", errors[0])
        self.assertIn(networking_audit.fleet_scope_args.DECLARED_SCOPE_TAIL, networking_audit.unenumerated_entry(errors, True)["error"])

    def test_an_unresolved_declaration_is_not_the_declared_sweep(self):
        # collect_fleet picks the unenumerated row's tail from sweep_is_declared;
        # under the fixed unresolved row the fleet's size is unknown, so the
        # tail must stay the unknown one.
        networking_audit.declared_scope.set("ops-mgmt", f"{networking_audit.fleet_scope_args.UNRESOLVED_SCOPE_ROW}=unresolved")
        self.assertFalse(networking_audit.declared_scope.sweep_is_declared(""))
        self.assertIn(networking_audit.UNENUMERATED_TAIL, networking_audit.unenumerated_entry([networking_audit.declared_scope.note()], networking_audit.declared_scope.sweep_is_declared(""))["error"])

    def test_the_flags_are_parsed_from_the_command_line(self):
        proc = subprocess.run([sys.executable, networking_audit.__file__, "--help"], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--scope-projects", proc.stdout)
        self.assertIn("--scope-unread", proc.stdout)

HC_RANGES = ["35.191.0.0/16", "130.211.0.0/22"]


def hc_allow(name="allow-hc", ports=("80",), priority=1000, **extra):
    """A health-check allow, the shape GKE and a user write for a backend."""
    return {
        "name": name,
        "network": NETWORK,
        "direction": "INGRESS",
        "priority": priority,
        "sourceRanges": list(HC_RANGES),
        "allowed": [{"IPProtocol": "tcp", "ports": list(ports)}],
        **extra,
    }


def blanket_deny(name="deny-web", ports=("80",), priority=900, **extra):
    """A user DENY from the whole IPv4 internet."""
    rule = {
        "name": name,
        "network": NETWORK,
        "direction": "INGRESS",
        "priority": priority,
        "sourceRanges": ["0.0.0.0/0"],
        # No `ports` key (ports=None) denies every TCP port.
        "denied": [{"IPProtocol": "tcp"} if ports is None else {"IPProtocol": "tcp", "ports": list(ports)}],
    }
    rule.update(extra)
    return rule


def backend(name="backend-1", **extra):
    """A live instance on NETWORK: a load balancer backend, internal only."""
    return {"name": name, "status": "RUNNING", "networkInterfaces": [{"network": NETWORK}], **extra}


def shadowed(firewalls, instances=None, **kwargs):
    return na.health_check_shadowed(firewalls, [backend()] if instances is None else instances, "p1", **kwargs)


class HealthCheckShadowedTest(unittest.TestCase):
    def test_a_higher_priority_deny_over_the_probe_ranges_is_flagged_once(self):
        hits, undecided = shadowed([hc_allow(), blanket_deny()])
        self.assertEqual(undecided, [])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "FirewallRule/deny-web")
        excerpt = hits[0]["excerpt"]
        self.assertIn("allow rule(s) allow-hc admit on tcp:80", excerpt)
        self.assertIn("backend-1", excerpt)
        self.assertIn("priority 900", excerpt)
        self.assertIn(na.HC_SHADOW_BLIND_SPOT, excerpt)
        # The allow is named without the object prefix, so a phrase graded on
        # `FirewallRule/` can only match the DENY.
        self.assertNotIn("FirewallRule/allow-hc", excerpt)

    def test_a_deny_wins_a_tie_and_loses_below(self):
        self.assertEqual(len(shadowed([hc_allow(priority=1000), blanket_deny(priority=1000)])[0]), 1)
        self.assertEqual(shadowed([hc_allow(priority=1000), blanket_deny(priority=1001)])[0], [])

    def test_a_missing_priority_is_the_default_on_both_sides(self):
        allow = hc_allow()
        allow.pop("priority")
        deny = blanket_deny()
        deny.pop("priority")
        self.assertEqual(len(shadowed([allow, deny])[0]), 1)

    def test_gke_destination_scoped_denies_are_never_flagged(self):
        """GKE 1.35.1+ writes `k8s-fw-<hash>-deny` from 0.0.0.0/0, all
        protocols, priority 1000, aimed at one load balancer's IP: beside an
        internal LB's node health-check allow at 1000, the tie would otherwise
        flag every cluster with an internal and an external LoadBalancer."""
        gke_deny = {
            "name": "k8s-fw-a1b2c3-deny",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": 1000,
            "sourceRanges": ["0.0.0.0/0"],
            "destinationRanges": ["198.51.100.20/32"],
            "denied": [{"IPProtocol": "all"}],
        }
        node_hc = hc_allow(name="k8s-1234abcd-node-hc", ports=("10256",), targetTags=["gke-c-node"])
        node = backend(tags={"items": ["gke-c-node"]})
        self.assertEqual(shadowed([node_hc, gke_deny], [node])[0], [])

    def test_a_deny_covering_part_of_the_ports_is_not_flagged(self):
        """`gke-<cluster>-exkubelet` denies tcp:10255 from the internet; a
        common deny of tcp:22 sits under GKE's tcp:1-65535 health-check allows.
        Neither covers what the allow opens."""
        wide_allow = hc_allow(name="gkegw1-l7-hc", ports=("1-65535",))
        self.assertEqual(shadowed([wide_allow, blanket_deny(name="deny-ssh", ports=("22",))])[0], [])
        exkubelet = blanket_deny(name="gke-c-exkubelet", ports=("10255",), priority=1000, targetTags=["gke-c-node"])
        allow = hc_allow(ports=("10255-10256",), targetTags=["gke-c-node"])
        self.assertEqual(shadowed([allow, exkubelet], [backend(tags={"items": ["gke-c-node"]})])[0], [])

    def test_ranges_and_unported_entries_cover_whole_spans(self):
        self.assertEqual(len(shadowed([hc_allow(ports=("80-90",)), blanket_deny(ports=("1-100",))])[0]), 1)
        self.assertEqual(len(shadowed([hc_allow(ports=("80", "443")), blanket_deny(ports=None)])[0]), 1)
        deny_all = blanket_deny(denied=[{"IPProtocol": "all"}])
        self.assertEqual(len(shadowed([hc_allow(), deny_all])[0]), 1)
        deny_iana = blanket_deny(denied=[{"IPProtocol": "6", "ports": ["80"]}])
        self.assertEqual(len(shadowed([hc_allow(), deny_iana])[0]), 1)
        deny_udp = blanket_deny(denied=[{"IPProtocol": "udp", "ports": ["80"]}])
        self.assertEqual(shadowed([hc_allow(), deny_udp])[0], [])

    def test_the_deny_blocks_the_probe_ranges_it_covers(self):
        """A DENY over some of the allow's probe ranges blocks those probes, and
        the excerpt names them and no others."""
        narrow = blanket_deny(sourceRanges=["35.191.0.0/16"])
        hits, _ = shadowed([hc_allow(), narrow])
        self.assertEqual(len(hits), 1)
        self.assertIn("blocks the health-check probes from 35.191.0.0/16 that allow rule(s) allow-hc", hits[0]["excerpt"])
        # 130.211.0.0/22 is a probe range like the others.
        legacy_only = blanket_deny(sourceRanges=["130.211.0.0/22"])
        hits, _ = shadowed([hc_allow(), legacy_only])
        self.assertIn("probes from 130.211.0.0/22 that", hits[0]["excerpt"])
        # Ranges the DENY leaves alone are not named.
        nlb = dict(hc_allow(), sourceRanges=["35.191.0.0/16", "209.85.152.0/22"])
        hits, _ = shadowed([nlb, narrow])
        self.assertIn("probes from 35.191.0.0/16 that", hits[0]["excerpt"])
        self.assertNotIn("209.85.152.0/22", hits[0]["excerpt"])
        # A fix must admit every range the DENY blocks: 35.191.0.0/16 alone
        # leaves 130.211.0.0/22 blocked under a blanket DENY.
        only_main = dict(hc_allow(name="fix", priority=800), sourceRanges=["35.191.0.0/16"])
        hits, _ = shadowed([hc_allow(), blanket_deny(), only_main])
        self.assertEqual(len(hits), 1)
        # ...and the excerpt names only the range still blocked, not the one the fix admits.
        self.assertIn("probes from 130.211.0.0/22 that", hits[0]["excerpt"])
        self.assertNotIn("35.191.0.0/16 that", hits[0]["excerpt"])
        # The same where the fix admits per instance, on another tag.
        tag_main = dict(hc_allow(name="fix", priority=800, targetTags=["web"]), sourceRanges=["35.191.0.0/16"])
        hits, _ = shadowed([hc_allow(), blanket_deny(), tag_main], [backend(tags={"items": ["web"]})])
        self.assertIn("probes from 130.211.0.0/22 that", hits[0]["excerpt"])
        self.assertNotIn("35.191.0.0/16 that", hits[0]["excerpt"])
        both = blanket_deny(sourceRanges=["35.191.0.0/16", "130.211.0.0/22"])
        self.assertEqual(len(shadowed([hc_allow(), both])[0]), 1)
        supernet = blanket_deny(sourceRanges=["35.0.0.0/8", "130.0.0.0/8"])
        self.assertEqual(len(shadowed([hc_allow(), supernet])[0]), 1)
        # Only the blocked ranges need admitting first: a fix for 35.191.0.0/16 alone clears it.
        fix = dict(hc_allow(name="fix", priority=800), sourceRanges=["35.191.0.0/16"])
        self.assertEqual(shadowed([hc_allow(), narrow, fix]), ([], []))
        # The same for a fix on another tag, decided per instance.
        tagged = backend(tags={"items": ["web"]})
        tag_fix = dict(hc_allow(name="fix", priority=800, targetTags=["web"]), sourceRanges=["35.191.0.0/16"])
        self.assertEqual(shadowed([hc_allow(), narrow, tag_fix], [tagged]), ([], []))
        # And where no instance is seen: the fix settles what would be undecided.
        network = na._network_key(NETWORK, "p1")
        self.assertEqual(shadowed([hc_allow(), narrow, fix], [], autopilot_networks={network: {"ap-1"}}), ([], []))

    def test_an_ipv4_deny_does_not_cover_an_ipv6_probe_allow(self):
        v6_allow = hc_allow(sourceRanges=["2600:2d00:1:b029::/64"])
        self.assertEqual(shadowed([v6_allow, blanket_deny()])[0], [])
        v6_deny = blanket_deny(sourceRanges=["::/0"])
        self.assertEqual(len(shadowed([v6_allow, v6_deny])[0]), 1)

    def test_an_allow_naming_no_probe_range_is_not_a_health_check_allow(self):
        self.assertEqual(shadowed([hc_allow(sourceRanges=["10.0.0.0/8"]), blanket_deny()])[0], [])

    def test_sources_are_a_union_and_tags_alone_match_no_probe(self):
        with_tag = blanket_deny(sourceTags=["bastion"])
        self.assertEqual(len(shadowed([hc_allow(), with_tag])[0]), 1)
        tags_only = blanket_deny(sourceTags=["bastion"])
        tags_only.pop("sourceRanges")
        self.assertEqual(shadowed([hc_allow(), tags_only])[0], [])
        no_source = blanket_deny()
        no_source.pop("sourceRanges")
        self.assertEqual(len(shadowed([hc_allow(), no_source])[0]), 1)

    def test_the_deny_reaches_the_instances_in_both_targets(self):
        """GCP applies a rule to each instance its target holds, so a DENY with a
        narrower target still blocks the instances that carry both targets."""
        web = backend(tags={"items": ["web"]})
        web_api = backend(name="backend-2", tags={"items": ["web", "api"]})
        allow = hc_allow(targetTags=["web"])
        self.assertEqual(len(shadowed([allow, blanket_deny(targetTags=["web", "api"])], [web])[0]), 1)
        # A DENY on another tag reaches only the instances that also carry it.
        self.assertEqual(shadowed([allow, blanket_deny(targetTags=["api"])], [web])[0], [])
        hits, _ = shadowed([allow, blanket_deny(targetTags=["api"])], [web, web_api])
        self.assertIn("1 instance(s)", hits[0]["excerpt"])
        self.assertIn("backend-2", hits[0]["excerpt"])
        self.assertNotIn("backend-1", hits[0]["excerpt"])
        # An allow with no target, or with more tags than the DENY, is still blocked where both apply.
        self.assertEqual(len(shadowed([hc_allow(), blanket_deny(targetTags=["web"])], [web])[0]), 1)
        self.assertEqual(len(shadowed([hc_allow(targetTags=["web", "api"]), blanket_deny(targetTags=["web"])], [web])[0]), 1)
        # Tags against service accounts are decided on the instance.
        account = "web@p1.iam.gserviceaccount.com"
        by_account = blanket_deny(targetServiceAccounts=[account])
        self.assertEqual(shadowed([allow, by_account], [web])[0], [])
        with_account = dict(web, serviceAccounts=[{"email": account}])
        self.assertEqual(len(shadowed([allow, by_account], [with_account])[0]), 1)
        # A narrower DENY reaching no visible instance is undecided, as any DENY
        # is, when an unseen instance can carry the allow's target.
        hidden = hc_allow(targetTags=["gk3-pool"])
        self.assertEqual(shadowed([hidden, blanket_deny(targetTags=["other"])], [web]), ([], ["deny-web (shadowing allow-hc)"]))
        # A fix allow on the DENY's own target admits first wherever the DENY applies.
        own_fix = hc_allow(name="fix", priority=800, targetTags=["other"])
        self.assertEqual(shadowed([hidden, blanket_deny(targetTags=["other"]), own_fix], [web]), ([], []))
        # The same undecided rule for an allow with no target on an Autopilot network.
        network = na._network_key(NETWORK, "p1")
        self.assertEqual(
            shadowed([hc_allow(), blanket_deny(targetTags=["other"])], [], autopilot_networks={network: {"ap-1"}}),
            ([], ["deny-web (shadowing allow-hc)"]),
        )

    def test_disabled_egress_or_other_network_rules_are_never_flagged(self):
        for label, deny in (
            ("disabled", blanket_deny(disabled=True)),
            ("egress", blanket_deny(direction="EGRESS")),
            ("other network", blanket_deny(network=OTHER_NETWORK)),
        ):
            with self.subTest(label):
                self.assertEqual(shadowed([hc_allow(), deny])[0], [])
        self.assertEqual(shadowed([hc_allow(disabled=True), blanket_deny()])[0], [])

    def test_no_live_backend_means_no_finding(self):
        """A DENY over the probe ranges on a network with no live backend blocks
        nothing anyone uses, the reading §2.6 gives a rule reaching no
        instance."""
        self.assertEqual(shadowed([hc_allow(), blanket_deny()], [])[0], [])
        stopped = backend(status="TERMINATED")
        self.assertEqual(shadowed([hc_allow(), blanket_deny()], [stopped])[0], [])
        elsewhere = {"name": "vm", "networkInterfaces": [{"network": OTHER_NETWORK}]}
        self.assertEqual(shadowed([hc_allow(), blanket_deny()], [elsewhere])[0], [])

    def test_a_target_no_visible_instance_carries_is_undecided(self):
        hits, undecided = shadowed([hc_allow(targetTags=["gk3-pool"]), blanket_deny()], [backend()])
        self.assertEqual(hits, [])
        self.assertEqual(undecided, ["deny-web (shadowing allow-hc)"])
        self.assertIn("deny-web (shadowing allow-hc)", na.hc_shadow_limitation(undecided))
        self.assertEqual(na.hc_shadow_limitation([]), "")

    def test_an_untargeted_allow_on_an_autopilot_network_is_undecided(self):
        network = na._network_key(NETWORK, "p1")
        hits, undecided = shadowed([hc_allow(), blanket_deny()], [], autopilot_networks={network: {"ap-1"}})
        self.assertEqual(hits, [])
        self.assertEqual(undecided, ["deny-web (shadowing allow-hc)"])
        # With no Autopilot cluster on the network, the same rules are clear.
        self.assertEqual(shadowed([hc_allow(), blanket_deny()], []), ([], []))

    def test_one_finding_per_deny_names_each_shadowed_allow(self):
        allows = [hc_allow(name=f"allow-hc-{i}") for i in range(5)]
        hits, _ = shadowed([*allows, blanket_deny()])
        self.assertEqual([h["object"] for h in hits], ["FirewallRule/deny-web"])
        self.assertIn("allow-hc-0, allow-hc-1, allow-hc-2, +2 more", hits[0]["excerpt"])

    def test_an_allow_above_the_deny_that_admits_the_probes_clears_it(self):
        """The remediation §2.8 names: an allow of the probe ranges at a higher
        priority than the DENY. Once it is in place the DENY blocks no probe."""
        self.assertEqual(shadowed([hc_allow(), blanket_deny(), hc_allow(name="allow-hc-fix", priority=800)])[0], [])
        world = dict(hc_allow(name="allow-web", priority=800), sourceRanges=["0.0.0.0/0"])
        self.assertEqual(shadowed([hc_allow(), blanket_deny(), world])[0], [])

    def test_an_allow_that_does_not_admit_every_probe_first_leaves_the_deny_flagged(self):
        both = ("80", "443")
        allow = hc_allow(ports=both)
        not_first = [
            # A tie goes to the DENY. From 0.0.0.0/0, so it is not a health-check
            # allow the DENY could be flagged through on its own.
            dict(hc_allow(name="fix", priority=900, ports=both), sourceRanges=["0.0.0.0/0"]),
            hc_allow(name="fix", priority=800, ports=("80",)),  # not every port
            dict(hc_allow(name="fix", priority=800, ports=both), sourceRanges=["35.191.0.0/16"]),  # not every range
            hc_allow(name="fix", priority=800, ports=both, targetTags=["other"]),  # not every target
            hc_allow(name="fix", priority=800, ports=both, network=OTHER_NETWORK),
            hc_allow(name="fix", priority=800, ports=both, disabled=True),
            hc_allow(name="fix", priority=800, ports=both, destinationRanges=["10.0.0.5/32"]),
        ]
        for rule in not_first:
            with self.subTest(rule=rule):
                hits, _ = shadowed([allow, blanket_deny(ports=None), rule])
                self.assertEqual([h["object"] for h in hits], ["FirewallRule/deny-web"])

    def test_allows_above_the_deny_that_admit_the_probes_between_them_clear_it(self):
        """The remediation split across rules: one allow per probe range, or
        one per port. Together they admit every probe before the DENY."""
        by_range = [
            dict(hc_allow(name=f"fix-{i}", priority=800), sourceRanges=[source])
            for i, source in enumerate(HC_RANGES)
        ]
        self.assertEqual(shadowed([hc_allow(), blanket_deny(), *by_range])[0], [])
        both = ("80", "443")
        by_port = [hc_allow(name="fix-80", priority=800), hc_allow(name="fix-443", priority=800, ports=("443",))]
        self.assertEqual(shadowed([hc_allow(ports=both), blanket_deny(ports=None), *by_port])[0], [])
        # One range left without its port, and the DENY still blocks those probes.
        partial = [by_range[0], dict(hc_allow(name="fix-1", priority=800, ports=("443",)), sourceRanges=[HC_RANGES[1]])]
        hits, _ = shadowed([hc_allow(), blanket_deny(), *partial])
        self.assertEqual([h["object"] for h in hits], ["FirewallRule/deny-web"])

    def test_two_backends_of_one_name_are_told_apart_by_zone(self):
        pair = [backend(name="web", zone=f"zones/{zone}") for zone in ("us-central1-a", "us-central1-b")]
        hits, _ = shadowed([hc_allow(), blanket_deny()], pair)
        self.assertIn("2 instance(s)", hits[0]["excerpt"])
        self.assertIn("web in us-central1-a, web in us-central1-b", hits[0]["excerpt"])

    def test_an_allow_on_another_tag_every_backend_carries_clears_it(self):
        """GCP picks the highest-priority rule that matches each instance, so a
        fix allow on a different tag clears the backends that carry that tag."""
        both = {"items": ["gke-node", "web"]}
        backends = [backend(name="web-1", tags=both), backend(name="web-2", tags=both)]
        allow = hc_allow(targetTags=["gke-node"])
        fix = hc_allow(name="fix", priority=800, targetTags=["web"])
        self.assertEqual(shadowed([allow, blanket_deny(), fix], backends), ([], []))
        # A backend without the fix's tag is still blocked, and only it is named.
        lone = backend(name="web-3", tags={"items": ["gke-node"]})
        hits, _ = shadowed([allow, blanket_deny(), fix], [*backends, lone])
        self.assertIn("1 instance(s)", hits[0]["excerpt"])
        self.assertIn("web-3", hits[0]["excerpt"])
        self.assertNotIn("web-1", hits[0]["excerpt"])
        # Admitted backends settle an untargeted allow even where hidden
        # Autopilot nodes would otherwise leave it undecided.
        network = na._network_key(NETWORK, "p1")
        untargeted_fix = hc_allow(name="fix", priority=800, targetTags=["web"])
        self.assertEqual(
            shadowed([hc_allow(), blanket_deny(), untargeted_fix], backends, autopilot_networks={network: {"ap-1"}}),
            ([], []),
        )

    def test_port_zero_reads_as_the_whole_tcp_space(self):
        """GCP accepts `0-65535` for every port; it and a block with no `ports`
        key must cover each other, on the shadowing side and the remediation side."""
        everything = hc_allow(ports=("0-65535",))
        self.assertEqual(len(shadowed([everything, blanket_deny(ports=None)])[0]), 1)
        fix = dict(hc_allow(name="fix", priority=800), allowed=[{"IPProtocol": "tcp"}])
        self.assertEqual(shadowed([everything, blanket_deny(ports=None), fix])[0], [])
        self.assertEqual(na._tcp_port_ranges([{"IPProtocol": "tcp", "ports": ["100-80", "80-", "x"]}]), [])

    def test_an_untargeted_allow_where_the_clusters_were_unread_is_undecided(self):
        hits, undecided = shadowed([hc_allow(), blanket_deny()], [], clusters_unread=["p1"])
        self.assertEqual(hits, [])
        self.assertEqual(undecided, ["deny-web (shadowing allow-hc)"])

    def test_the_excerpt_names_only_the_allows_that_reach_a_backend(self):
        unreached = hc_allow(name="allow-gk3", ports=("8080",), targetTags=["gk3-pool"])
        hits, _ = shadowed([hc_allow(), unreached, blanket_deny(ports=None)])
        excerpt = hits[0]["excerpt"]
        self.assertIn("allow rule(s) allow-hc admit on tcp:80;", excerpt)
        self.assertNotIn("allow-gk3", excerpt)
        self.assertNotIn("8080", excerpt)


class HealthCheckShadowedCollectTest(unittest.TestCase):
    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)
        self.addCleanup(networking_audit.FIREWALL_READS.clear)

    def test_the_project_target_carries_the_candidate_and_its_reads(self):
        answers = project_answers(**{"firewall-rules list": [hc_allow(), blanket_deny()], "instances list": [backend()]})
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        found = [c for c in entry["candidates"] if c["check"] == "firewall-health-check-shadowed"]
        self.assertEqual([c["object"] for c in found], ["FirewallRule/deny-web"])
        self.assertEqual(found[0]["severity"], "major")
        self.assertIn("gcloud compute firewall-rules list --project=p1", found[0]["command"])
        self.assertIn("gcloud compute instances list --project=p1", found[0]["command"])

    def test_a_host_projects_deny_reaches_a_service_project_backend(self):
        """The rules live in the Shared VPC host and the backend in a service
        project: measured against its own project's instances alone, the host
        never fires."""
        allow = dict(hc_allow(name="host-allow-hc"), network=HOST_NETWORK)
        deny = dict(blanket_deny(name="host-deny-web"), network=HOST_NETWORK)
        vm = {"name": "svc-backend", "status": "RUNNING", "networkInterfaces": [{"network": HOST_NETWORK}]}
        per_project = {
            "host": project_answers(**{"firewall-rules list": [allow, deny]}),
            "svc": project_answers(**{"instances list": [vm]}),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        by_name = {e["name"]: e for e in manifest["clusters"]}
        found = [c for c in by_name["project/host"]["candidates"] if c["check"] == "firewall-health-check-shadowed"]
        self.assertEqual([c["object"] for c in found], ["FirewallRule/host-deny-web"])
        self.assertIn("svc-backend", found[0]["excerpt"])
        self.assertIn("gcloud compute instances list --project=svc", found[0]["command"])

    def test_same_named_backends_in_two_service_projects_are_two_instances(self):
        """`gcloud` gives every instance its selfLink, which names its project."""
        allow = dict(hc_allow(name="host-allow-hc"), network=HOST_NETWORK)
        deny = dict(blanket_deny(name="host-deny-web"), network=HOST_NETWORK)
        vm = {"name": "web", "status": "RUNNING", "networkInterfaces": [{"network": HOST_NETWORK}]}
        per_project = {
            "host": project_answers(**{"firewall-rules list": [allow, deny]}),
            "svc-a": project_answers(**{"instances list": [dict(vm, zone="zones/us-central1-a", selfLink="https://www.googleapis.com/compute/v1/projects/svc-a/zones/us-central1-a/instances/web")]}),
            "svc-b": project_answers(**{"instances list": [dict(vm, zone="zones/us-central1-a", selfLink="https://www.googleapis.com/compute/v1/projects/svc-b/zones/us-central1-a/instances/web")]}),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc-a", "svc-b"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        by_name = {e["name"]: e for e in manifest["clusters"]}
        found = [c for c in by_name["project/host"]["candidates"] if c["check"] == "firewall-health-check-shadowed"]
        self.assertIn("2 instance(s)", found[0]["excerpt"])
        self.assertIn("web (svc-a), web (svc-b)", found[0]["excerpt"])
        self.assertIn("gcloud compute instances list --project=svc-a", found[0]["command"])
        self.assertIn("gcloud compute instances list --project=svc-b", found[0]["command"])

    def test_a_failed_instance_read_costs_the_check_without_a_second_read(self):
        """A project whose firewall reads failed is left out of the fleet pass,
        so a verdict from a second read would stand on its own instances alone."""
        calls = []
        answers = project_answers(**{
            "firewall-rules list": [hc_allow(), blanket_deny()],
            "instances list": (1, "ERROR: PERMISSION_DENIED"),
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers}, calls)), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        unevaluated = {u["check"]: u["reason"] for u in entry["checks_unevaluated"]}
        self.assertIn("PERMISSION_DENIED", unevaluated["firewall-health-check-shadowed"])
        self.assertEqual(sum("instances list" in " ".join(c) for c in calls), 1)
        self.assertEqual([c for c in entry["candidates"] if c["check"] == "firewall-health-check-shadowed"], [])

    def fleet_target(self, **answers):
        per_project = {"p1": project_answers(**{"firewall-rules list": [hc_allow(), blanket_deny()], **answers})}
        with patch.object(networking_audit, "get_target_projects", return_value=["p1"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        return {e["name"]: e for e in manifest["clusters"]}["project/p1"]

    def test_the_fleet_pass_keeps_the_undecided_sentence_for_an_autopilot_network(self):
        cluster = {
            "name": "ap-1",
            "location": "us-central1",
            "autopilot": {"enabled": True},
            "networkConfig": {"network": "projects/p1/global/networks/default"},
        }
        target = self.fleet_target(**{"clusters list": [cluster]})
        self.assertIn(networking_audit.hc_shadow_limitation(["deny-web (shadowing allow-hc)"]), target["limitations"])

    def test_the_fleet_pass_keeps_the_undecided_sentence_when_the_clusters_were_unread(self):
        target = self.fleet_target(**{"clusters list": (1, "ERROR: PERMISSION_DENIED")})
        self.assertIn(networking_audit.hc_shadow_limitation(["deny-web (shadowing allow-hc)"]), target["limitations"])
        # With the clusters read and none on the network, the same rules are clear.
        self.assertNotIn(
            networking_audit.hc_shadow_limitation(["deny-web (shadowing allow-hc)"]),
            self.fleet_target().get("limitations", []),
        )


MASTER_CIDR = "172.16.0.0/28"


def private_cluster(
    name="priv-c",
    location="us-central1-a",
    network=NETWORK,
    master_cidr=MASTER_CIDR,
    private_nodes=True,
    **extra,
):
    return {
        "name": name,
        "location": location,
        "network": network,
        "networkConfig": {"network": network},
        "privateClusterConfig": {
            "enablePrivateNodes": private_nodes,
            "masterIpv4CidrBlock": master_cidr,
        },
        "addonsConfig": {"dnsCacheConfig": {"enabled": True}},
        **extra,
    }


def default_deny_ingress(name="deny-all-ingress", priority=65534, network=NETWORK, **extra):
    rule = {
        "name": name,
        "network": network,
        "direction": "INGRESS",
        "priority": priority,
        "sourceRanges": ["0.0.0.0/0"],
        "denied": [{"IPProtocol": "all"}],
    }
    rule.update(extra)
    return rule


def default_deny_egress(name="deny-all-egress", priority=65534, network=NETWORK, **extra):
    rule = {
        "name": name,
        "network": network,
        "direction": "EGRESS",
        "priority": priority,
        "destinationRanges": ["0.0.0.0/0"],
        "denied": [{"IPProtocol": "all"}],
    }
    rule.update(extra)
    return rule


def control_plane_allow(
    name="allow-master",
    ports=("443", "8443", "9443", "10250"),
    priority=1000,
    network=NETWORK,
    source=MASTER_CIDR,
    **extra,
):
    rule = {
        "name": name,
        "network": network,
        "direction": "INGRESS",
        "priority": priority,
        "sourceRanges": [source],
        "allowed": [{"IPProtocol": "tcp", "ports": list(ports)}],
    }
    rule.update(extra)
    return rule


def vip_egress_allow(
    name="allow-google-apis",
    cidr="199.36.153.8/30",
    ports=("443",),
    priority=1000,
    network=NETWORK,
    **extra,
):
    rule = {
        "name": name,
        "network": network,
        "direction": "EGRESS",
        "priority": priority,
        "destinationRanges": [cidr],
        "allowed": [{"IPProtocol": "tcp", "ports": list(ports)}],
    }
    rule.update(extra)
    return rule


class DefaultDenyMissingGkeRulesTest(unittest.TestCase):
    """SOP 2.9: `firewall-default-deny-missing-gke-rules`."""

    def test_open_vpc_without_deny_rules_is_clean(self):
        self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], [], "p1"), [])

    def test_flags_missing_control_plane_ingress_ports_under_default_deny(self):
        hits = na.check_default_deny_gke_rules([private_cluster()], [default_deny_ingress()], "p1")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["object"], "Cluster/us-central1-a/priv-c")
        excerpt = hits[0]["excerpt"]
        self.assertIn(f"control-plane ingress from masterIpv4CidrBlock {MASTER_CIDR}", excerpt)
        self.assertIn("tcp:443, tcp:8443, tcp:9443, tcp:10250", excerpt)
        self.assertIn("deny-all-ingress (priority 65534)", excerpt)
        self.assertIn(na.FIREWALL_POLICY_BLIND_SPOT, excerpt)

    def test_partial_control_plane_allow_reports_only_the_missing_webhook_ports(self):
        """GKE's default master rule opens 443 and 10250; custom admission
        webhooks on 8443 and 9443 still fail under a default-deny ingress rule."""
        partial_allow = control_plane_allow(ports=("443", "10250"), priority=1000)
        hits = na.check_default_deny_gke_rules([private_cluster()], [default_deny_ingress(), partial_allow], "p1")
        self.assertEqual(len(hits), 1)
        self.assertIn("on tcp:8443, tcp:9443 is blocked", hits[0]["excerpt"])
        self.assertNotIn("tcp:10250", hits[0]["excerpt"])

    def test_higher_priority_control_plane_allow_clears_ingress(self):
        rules = [default_deny_ingress(priority=65534), control_plane_allow(priority=1000)]
        self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], rules, "p1"), [])

        # Split across two higher-priority allow rules (kubelet + webhooks).
        split_allows = [
            control_plane_allow(name="allow-kubelet", ports=("443", "10250"), priority=1000),
            control_plane_allow(name="allow-webhooks", ports=("8443", "9443"), priority=1000),
        ]
        self.assertEqual(
            na.check_default_deny_gke_rules([private_cluster()], [default_deny_ingress(), *split_allows], "p1"),
            [],
        )

    def test_equal_or_lower_priority_control_plane_allow_stays_flagged(self):
        """In GCP a DENY wins a tie at equal priority."""
        for allow_prio in (1000, 1100):
            with self.subTest(allow_priority=allow_prio):
                rules = [default_deny_ingress(priority=1000), control_plane_allow(priority=allow_prio)]
                hits = na.check_default_deny_gke_rules([private_cluster()], rules, "p1")
                self.assertEqual(len(hits), 1)

    def test_health_check_ingress_is_omitted_without_an_active_load_balancer(self):
        """Without a forwarding rule or backend service on the network, missing
        health-check allows are not flagged."""
        rules = [default_deny_ingress(priority=65534), control_plane_allow(priority=1000)]
        self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], rules, "p1"), [])
        # A PSC service-attachment forwarding rule is not a load balancer.
        psc_rule = {
            "name": "psc-ep",
            "target": "projects/p1/regions/us-central1/serviceAttachments/sa-1",
            "pscConnectionStatus": "ACCEPTED",
        }
        self.assertEqual(
            na.check_default_deny_gke_rules([private_cluster()], rules, "p1", forwarding_rules=[psc_rule]),
            [],
        )

    def test_health_check_ingress_is_flagged_when_forwarding_rule_or_backend_service_exists(self):
        rules = [default_deny_ingress(priority=65534), control_plane_allow(priority=1000)]
        for label, kwargs in (
            ("forwarding_rule", {"forwarding_rules": [passthrough()]}),
            ("backend_service", {"backend_services": [{"name": "web-bs", "network": NETWORK}]}),
        ):
            with self.subTest(label):
                hits = na.check_default_deny_gke_rules([private_cluster()], rules, "p1", **kwargs)
                self.assertEqual(len(hits), 1)
                self.assertIn("health-check ingress from 35.191.0.0/16, 130.211.0.0/22", hits[0]["excerpt"])

        # Allowing only one of the two probe ranges leaves the other flagged.
        one_range = hc_allow(sourceRanges=["35.191.0.0/16"], priority=1000)
        hits = na.check_default_deny_gke_rules(
            [private_cluster()], [*rules, one_range], "p1", forwarding_rules=[passthrough()]
        )
        self.assertEqual(len(hits), 1)
        self.assertIn("health-check ingress from 130.211.0.0/22", hits[0]["excerpt"])
        self.assertNotIn("35.191.0.0/16", hits[0]["excerpt"])

        # Allowing both probe ranges above the deny clears the check.
        both_ranges = hc_allow(priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()], [*rules, both_ranges], "p1", forwarding_rules=[passthrough()]
            ),
            [],
        )

    def test_narrow_management_or_gke_lb_ip_deny_does_not_trigger_health_check_or_node_deny(self):
        """A deny of tcp:22 or tcp:10255, or a /32 GKE LB IP deny, is not a
        default-deny blocking node health checks."""
        deny_ssh = default_deny_ingress(name="deny-ssh", denied=[{"IPProtocol": "tcp", "ports": ["22"]}])
        deny_exkubelet = default_deny_ingress(name="gke-exkubelet", denied=[{"IPProtocol": "tcp", "ports": ["10255"]}])
        gke_lb_deny = default_deny_ingress(name="k8s-fw-deny", destinationRanges=["198.51.100.20/32"])
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [deny_ssh, deny_exkubelet, gke_lb_deny],
                "p1",
                forwarding_rules=[passthrough()],
            ),
            [],
        )

    def test_egress_default_deny_flags_private_cluster_without_cloud_nat_or_vip_allow(self):
        hits = na.check_default_deny_gke_rules([private_cluster()], [default_deny_egress()], "p1")
        self.assertEqual(len(hits), 1)
        excerpt = hits[0]["excerpt"]
        self.assertIn("Google API VIP egress to 199.36.153.8/30 or 199.36.153.4/30 on tcp:443", excerpt)
        self.assertIn("deny-all-egress (priority 65534)", excerpt)
        self.assertIn("without a higher-priority allow or regional Cloud NAT in us-central1", excerpt)

    def test_pga_or_restricted_vip_allow_above_egress_deny_clears_egress(self):
        for vip in ("199.36.153.8/30", "199.36.153.4/30"):
            with self.subTest(vip=vip):
                rules = [default_deny_egress(priority=65534), vip_egress_allow(cidr=vip, priority=1000)]
                self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], rules, "p1"), [])

        # Tie or lower-priority VIP allow stays flagged.
        for allow_prio in (1000, 1200):
            with self.subTest(allow_priority=allow_prio):
                rules = [default_deny_egress(priority=1000), vip_egress_allow(priority=allow_prio)]
                self.assertEqual(len(na.check_default_deny_gke_rules([private_cluster()], rules, "p1")), 1)

        # An egress deny targeting only one VIP /30 leaves the other VIP /30 open
        # through GCP's implied egress allow and does not flag the cluster.
        only_pga_deny = default_deny_egress(name="deny-pga-only", destinationRanges=["199.36.153.8/30"])
        self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], [only_pga_deny], "p1"), [])
        only_restricted_deny = default_deny_egress(
            name="deny-restricted-only", destinationRanges=["199.36.153.4/30"]
        )
        self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], [only_restricted_deny], "p1"), [])
        # Denying both VIP ranges separately without a higher-priority allow flags the cluster.
        self.assertEqual(
            len(na.check_default_deny_gke_rules([private_cluster()], [only_pga_deny, only_restricted_deny], "p1")),
            1,
        )

    def test_regional_cloud_nat_or_public_nodes_exempts_vip_egress(self):
        # Public-node cluster (`enablePrivateNodes: False`) is not flagged for VIP egress.
        pub = private_cluster(private_nodes=False)
        self.assertEqual(na.check_default_deny_gke_rules([pub], [default_deny_egress()], "p1"), [])

        # Regional Cloud NAT in the cluster's region on the cluster's network clears VIP egress.
        nat_router = {
            "name": "nat-r",
            "region": "projects/p1/regions/us-central1",
            "network": NETWORK,
            "nats": [{"name": "nat-gw"}],
        }
        self.assertEqual(
            na.check_default_deny_gke_rules([private_cluster()], [default_deny_egress()], "p1", routers=[nat_router]),
            [],
        )

        # Cloud NAT in a different region, on another network, or a BGP-only router does not clear VIP egress.
        other_region = {**nat_router, "region": "projects/p1/regions/us-east1"}
        other_net = {**nat_router, "network": OTHER_NETWORK}
        bgp_only = {**nat_router, "nats": []}
        for label, router in (("other_region", other_region), ("other_net", other_net), ("bgp_only", bgp_only)):
            with self.subTest(label):
                self.assertEqual(
                    len(
                        na.check_default_deny_gke_rules(
                            [private_cluster()], [default_deny_egress()], "p1", routers=[router]
                        )
                    ),
                    1,
                )

    def test_node_tags_and_service_accounts_scope_allows_and_denies(self):
        # An allow targeting the cluster's GKE node tag prefix (`gke-<cluster>-...`) clears the deny.
        gke_tag_allow = control_plane_allow(targetTags=["gke-priv-c-1234-node"], priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules([private_cluster()], [default_deny_ingress(), gke_tag_allow], "p1"),
            [],
        )

        # An allow targeting another cluster's tag or a bastion tag does not clear the deny.
        wrong_tag_allow = control_plane_allow(targetTags=["gke-other-cluster-node"], priority=1000)
        self.assertEqual(
            len(na.check_default_deny_gke_rules([private_cluster()], [default_deny_ingress(), wrong_tag_allow], "p1")),
            1,
        )

        # A sibling cluster whose name starts with `<cluster>-` (`priv-c-staging`)
        # does not match `priv-c`'s GKE auto-generated node tag prefix.
        sibling_tag_allow = control_plane_allow(targetTags=["gke-priv-c-staging-1a2b3c4d-node"], priority=1000)
        self.assertEqual(
            len(na.check_default_deny_gke_rules([private_cluster()], [default_deny_ingress(), sibling_tag_allow], "p1")),
            1,
        )
        sibling_tag_deny = default_deny_ingress(targetTags=["gke-priv-c-staging-1a2b3c4d-node"])
        self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], [sibling_tag_deny], "p1"), [])

        # A custom node pool tag or service account on the cluster matches an allow carrying it,
        # and GKE's auto-generated `gke-<cluster>-<hash>-node` tag still matches a pool that also
        # carries custom network tags.
        custom_cluster = private_cluster(
            nodePools=[{"name": "pool-1", "config": {"tags": ["custom-node"], "serviceAccount": "nodes@p1.iam.gserviceaccount.com"}}]
        )
        tag_allow = control_plane_allow(targetTags=["custom-node"], priority=1000)
        sa_allow = control_plane_allow(targetServiceAccounts=["nodes@p1.iam.gserviceaccount.com"], priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules([custom_cluster], [default_deny_ingress(), tag_allow], "p1"), []
        )
        self.assertEqual(
            na.check_default_deny_gke_rules([custom_cluster], [default_deny_ingress(), sa_allow], "p1"), []
        )
        self.assertEqual(
            na.check_default_deny_gke_rules([custom_cluster], [default_deny_ingress(), gke_tag_allow], "p1"), []
        )
        gke_tag_deny = default_deny_ingress(targetTags=["gke-priv-c-1234-node"])
        self.assertEqual(
            len(na.check_default_deny_gke_rules([custom_cluster], [gke_tag_deny], "p1")), 1
        )
        # Generic `gke-node` fallback applies only when a pool has no explicit tags in the listing.
        generic_tag_allow = control_plane_allow(targetTags=["gke-node"], priority=1000)
        self.assertEqual(
            len(na.check_default_deny_gke_rules([custom_cluster], [default_deny_ingress(), generic_tag_allow], "p1")),
            1,
        )

        # A deny targeting only a non-cluster tag (`bastion`) does not block the cluster.
        bastion_deny = default_deny_ingress(targetTags=["bastion"])
        self.assertEqual(na.check_default_deny_gke_rules([private_cluster()], [bastion_deny], "p1"), [])

    def test_multi_pool_cluster_remains_flagged_when_allow_covers_only_one_pool(self):
        """An allow targeting only pool-a's tag or service account leaves pool-b
        blocked under a VPC-wide deny rule."""
        multi_pool = private_cluster(
            nodePools=[
                {"name": "pool-a", "config": {"tags": ["pool-a-tag"], "serviceAccount": "sa-a@p1.iam.gserviceaccount.com"}},
                {"name": "pool-b", "config": {"tags": ["pool-b-tag"], "serviceAccount": "sa-b@p1.iam.gserviceaccount.com"}},
            ]
        )
        allow_a_only = control_plane_allow(targetTags=["pool-a-tag"], priority=1000)
        self.assertEqual(
            len(na.check_default_deny_gke_rules([multi_pool], [default_deny_ingress(), allow_a_only], "p1")),
            1,
        )
        allow_b_also = control_plane_allow(name="allow-master-b", targetTags=["pool-b-tag"], priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules([multi_pool], [default_deny_ingress(), allow_a_only, allow_b_also], "p1"),
            [],
        )

    def test_load_balancers_and_routers_without_network_do_not_bleed_onto_non_default_vpc(self):
        """An external forwarding rule, backend service, or router without
        `network` belongs to the `default` VPC, never to an isolated custom VPC
        in the same project."""
        isolated_cluster = private_cluster(
            network=OTHER_NETWORK,
            subnetwork="projects/p1/regions/us-central1/subnetworks/isolated-sub",
        )
        deny_in = default_deny_ingress(network=OTHER_NETWORK)
        cp_allow = control_plane_allow(network=OTHER_NETWORK, priority=1000)
        # External LB without `network` or `subnetwork`, internal LB on `default-sub`,
        # and backend service without `network` do not trigger health-check ingress on `isolated`.
        ext_lb = passthrough()
        other_sub_lb = passthrough(
            name="ilb-default",
            subnetwork="projects/p1/regions/us-central1/subnetworks/default-sub",
        )
        default_bs = {"name": "default-bs"}
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [isolated_cluster],
                [deny_in, cp_allow],
                "p1",
                forwarding_rules=[ext_lb, other_sub_lb],
                backend_services=[default_bs],
            ),
            [],
        )
        # An internal LB on the cluster's own `isolated-sub` subnet DOES trigger health-check ingress.
        isolated_sub_lb = passthrough(
            name="ilb-isolated",
            subnetwork="projects/p1/regions/us-central1/subnetworks/isolated-sub",
        )
        hits = na.check_default_deny_gke_rules(
            [isolated_cluster],
            [deny_in, cp_allow],
            "p1",
            forwarding_rules=[isolated_sub_lb],
        )
        self.assertEqual(len(hits), 1)
        self.assertIn("ilb-isolated", hits[0]["excerpt"])

        # A router without `network` does not satisfy Cloud NAT for `isolated`.
        networkless_router = {
            "name": "default-nat-r",
            "region": "projects/p1/regions/us-central1",
            "nats": [{"name": "nat-gw"}],
        }
        deny_out = default_deny_egress(network=OTHER_NETWORK)
        self.assertEqual(
            len(
                na.check_default_deny_gke_rules(
                    [isolated_cluster], [deny_out], "p1", routers=[networkless_router]
                )
            ),
            1,
        )

    def test_cluster_network_inferred_from_subnetwork_when_network_omitted(self):
        sub_only_cluster = {
            "name": "sub-c",
            "location": "us-central1-a",
            "subnetwork": "projects/p1/regions/us-central1/subnetworks/isolated",
            "privateClusterConfig": {"enablePrivateNodes": True, "masterIpv4CidrBlock": MASTER_CIDR},
        }
        self.assertEqual(
            na._cluster_network_key(sub_only_cluster, "p1"),
            "projects/p1/global/networks/isolated",
        )

    def test_health_check_port_coverage_rejects_udp_deny_ssh_allow_and_narrow_world_allow(self):
        base_rules = [default_deny_ingress(priority=65534), control_plane_allow(priority=1000)]
        # A UDP-only deny on the probe ranges does not block TCP health checks.
        udp_probe_deny = {
            "name": "deny-hc-udp",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": 900,
            "sourceRanges": list(HC_RANGES),
            "denied": [{"IPProtocol": "udp"}],
        }
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [control_plane_allow(priority=1000), udp_probe_deny],
                "p1",
                forwarding_rules=[passthrough()],
            ),
            [],
        )
        # An allow from the probe ranges on tcp:22 only does not clear a TCP default-deny.
        ssh_probe_allow = hc_allow(name="allow-hc-ssh", ports=("22",), priority=1000)
        self.assertEqual(
            len(
                na.check_default_deny_gke_rules(
                    [private_cluster()],
                    [*base_rules, ssh_probe_allow],
                    "p1",
                    forwarding_rules=[passthrough()],
                )
            ),
            1,
        )
        # A world-open allow on tcp:80 alone does not clear a blanket TCP deny that still blocks 10256 and NodePorts.
        world_port_80 = world_open(name="allow-http", ports=("80",), priority=1000)
        self.assertEqual(
            len(
                na.check_default_deny_gke_rules(
                    [private_cluster()],
                    [*base_rules, world_port_80],
                    "p1",
                    forwarding_rules=[passthrough()],
                )
            ),
            1,
        )
        # A narrow higher-priority deny on tcp:8080 cleared by an allow on tcp:8080
        # does not mask a lower-priority blanket default-deny.
        deny_8080 = default_deny_ingress(
            name="deny-8080",
            priority=500,
            denied=[{"IPProtocol": "tcp", "ports": ["8080"]}],
        )
        allow_8080 = world_open(name="allow-8080", ports=("8080",), priority=400)
        hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [*base_rules, deny_8080, allow_8080],
            "p1",
            forwarding_rules=[passthrough()],
        )
        self.assertEqual(len(hits), 1)
        self.assertIn("deny-all-ingress (priority 65534)", hits[0]["excerpt"])
        self.assertNotIn("deny-8080", hits[0]["excerpt"])
        # An explicit probe-range allow on one health-check port (tcp:80) does not clear
        # an explicit probe-range deny on a different health-check port (tcp:10256) or a
        # blanket default-deny.
        deny_10256 = {
            "name": "deny-hc-10256",
            "network": NETWORK,
            "direction": "INGRESS",
            "priority": 1000,
            "sourceRanges": list(HC_RANGES),
            "denied": [{"IPProtocol": "tcp", "ports": ["10256"]}],
        }
        allow_hc_80 = hc_allow(name="allow-hc-80", ports=("80",), priority=900)
        hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [control_plane_allow(priority=1000), deny_10256, allow_hc_80],
            "p1",
            forwarding_rules=[passthrough()],
        )
        self.assertEqual(len(hits), 1)
        self.assertIn("deny-hc-10256 (priority 1000)", hits[0]["excerpt"])
        allow_hc_10256 = hc_allow(name="allow-hc-10256", ports=("10256",), priority=900)
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [control_plane_allow(priority=1000), deny_10256, allow_hc_10256],
                "p1",
                forwarding_rules=[passthrough()],
            ),
            [],
        )

    def test_split_cidr_allows_and_partial_cidr_denies_across_all_three_arms(self):
        """Split higher-priority allow rules whose CIDRs collapse to the
        required range clear the deny, incomplete split allows remain flagged,
        and a deny overlapping only part of a required range is caught."""
        # 1. Control-plane ingress (`172.16.0.0/28` split into two `/29` blocks).
        cp_half_1 = control_plane_allow(name="allow-cp-1", source="172.16.0.0/29", priority=1000)
        cp_half_2 = control_plane_allow(name="allow-cp-2", source="172.16.0.8/29", priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [default_deny_ingress(priority=65534), cp_half_1, cp_half_2],
                "p1",
            ),
            [],
        )
        # Only one `/29` allow leaves the other half of `172.16.0.0/28` blocked.
        self.assertEqual(
            len(
                na.check_default_deny_gke_rules(
                    [private_cluster()],
                    [default_deny_ingress(priority=65534), cp_half_1],
                    "p1",
                )
            ),
            1,
        )
        # A partial deny on `172.16.0.0/29` overlaps `172.16.0.0/28` and is flagged.
        partial_cp_deny = default_deny_ingress(
            name="deny-cp-half",
            priority=1000,
            sourceRanges=["172.16.0.0/29"],
        )
        cp_hits = na.check_default_deny_gke_rules([private_cluster()], [partial_cp_deny], "p1")
        self.assertEqual(len(cp_hits), 1)
        self.assertIn("deny-cp-half (priority 1000)", cp_hits[0]["excerpt"])

        # 2. Health-check ingress (`130.211.0.0/22` split into two `/23` blocks).
        hc_35 = hc_allow(name="allow-hc-35", sourceRanges=["35.191.0.0/16"], priority=1000)
        hc_130_1 = hc_allow(name="allow-hc-130-1", sourceRanges=["130.211.0.0/23"], priority=1000)
        hc_130_2 = hc_allow(name="allow-hc-130-2", sourceRanges=["130.211.2.0/23"], priority=1000)
        base_cp = [default_deny_ingress(priority=65534), control_plane_allow(priority=1000)]
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [*base_cp, hc_35, hc_130_1, hc_130_2],
                "p1",
                forwarding_rules=[passthrough()],
            ),
            [],
        )
        # Missing the second `/23` of `130.211.0.0/22` keeps `130.211.0.0/22` flagged.
        partial_hc_allow_hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [*base_cp, hc_35, hc_130_1],
            "p1",
            forwarding_rules=[passthrough()],
        )
        self.assertEqual(len(partial_hc_allow_hits), 1)
        self.assertIn("health-check ingress from 130.211.0.0/22", partial_hc_allow_hits[0]["excerpt"])
        # A partial deny on `130.211.0.0/23` overlaps `130.211.0.0/22` and is flagged.
        partial_hc_deny = default_deny_ingress(
            name="deny-hc-half",
            priority=1000,
            sourceRanges=["130.211.0.0/23"],
            denied=[{"IPProtocol": "tcp", "ports": ["80"]}],
        )
        hc_hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [control_plane_allow(priority=1000), partial_hc_deny],
            "p1",
            forwarding_rules=[passthrough()],
        )
        self.assertEqual(len(hc_hits), 1)
        self.assertIn("deny-hc-half (priority 1000)", hc_hits[0]["excerpt"])

        # 3. Google API VIP egress (`199.36.153.8/30` split across four `/32` rules).
        pga_32_allows = [
            vip_egress_allow(name=f"allow-pga-{octet}", cidr=f"199.36.153.{octet}/32", priority=1000)
            for octet in (8, 9, 10, 11)
        ]
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [default_deny_egress(priority=65534), *pga_32_allows],
                "p1",
            ),
            [],
        )
        # Three of the four `/32` rules leave `199.36.153.11/32` blocked.
        self.assertEqual(
            len(
                na.check_default_deny_gke_rules(
                    [private_cluster()],
                    [default_deny_egress(priority=65534), *pga_32_allows[:3]],
                    "p1",
                )
            ),
            1,
        )
        # Partial egress denies overlapping part of each VIP `/30` are caught.
        partial_pga_deny = default_deny_egress(
            name="deny-pga-half",
            priority=1000,
            destinationRanges=["199.36.153.8/31"],
        )
        partial_restricted_deny = default_deny_egress(
            name="deny-restricted-half",
            priority=1000,
            destinationRanges=["199.36.153.4/31"],
        )
        vip_hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [partial_pga_deny, partial_restricted_deny],
            "p1",
        )
        self.assertEqual(len(vip_hits), 1)
        self.assertIn("deny-pga-half (priority 1000)", vip_hits[0]["excerpt"])
        self.assertIn("deny-restricted-half (priority 1000)", vip_hits[0]["excerpt"])

        # 4. A higher-priority partial-CIDR deny cleared by an equally narrow
        # allow above it does not cause a false positive when a lower-priority
        # full-CIDR allow covers the blanket deny below, and does not mask the
        # lower-priority blanket deny when the full-CIDR allow is absent.
        cp_allow_narrow_400 = control_plane_allow(name="allow-cp-narrow", source="172.16.0.0/29", priority=400)
        cp_deny_narrow_500 = default_deny_ingress(
            name="deny-cp-narrow", priority=500, sourceRanges=["172.16.0.0/29"]
        )
        cp_allow_full_1000 = control_plane_allow(name="allow-cp-full", source="172.16.0.0/28", priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [cp_allow_narrow_400, cp_deny_narrow_500, cp_allow_full_1000, default_deny_ingress(priority=65534)],
                "p1",
            ),
            [],
        )
        layered_cp_hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [cp_allow_narrow_400, cp_deny_narrow_500, default_deny_ingress(priority=65534)],
            "p1",
        )
        self.assertEqual(len(layered_cp_hits), 1)
        self.assertIn("deny-all-ingress (priority 65534)", layered_cp_hits[0]["excerpt"])
        self.assertNotIn("deny-cp-narrow", layered_cp_hits[0]["excerpt"])

        # Same layered partial-deny behavior on health-check ingress and VIP egress.
        hc_allow_narrow_400 = hc_allow(name="allow-hc-narrow", sourceRanges=["130.211.0.0/23"], priority=400)
        hc_deny_narrow_500 = default_deny_ingress(
            name="deny-hc-narrow",
            priority=500,
            sourceRanges=["130.211.0.0/23"],
            denied=[{"IPProtocol": "tcp", "ports": ["80"]}],
        )
        hc_allow_full_1000 = hc_allow(name="allow-hc-full", priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [*base_cp, hc_allow_narrow_400, hc_deny_narrow_500, hc_allow_full_1000],
                "p1",
                forwarding_rules=[passthrough()],
            ),
            [],
        )
        layered_hc_hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [*base_cp, hc_allow_narrow_400, hc_deny_narrow_500, hc_35],
            "p1",
            forwarding_rules=[passthrough()],
        )
        self.assertEqual(len(layered_hc_hits), 1)
        self.assertIn("deny-all-ingress (priority 65534)", layered_hc_hits[0]["excerpt"])
        self.assertNotIn("deny-hc-narrow", layered_hc_hits[0]["excerpt"])

        vip_allow_narrow_400 = vip_egress_allow(name="allow-pga-narrow", cidr="199.36.153.8/31", priority=400)
        vip_deny_narrow_500 = default_deny_egress(
            name="deny-pga-narrow", priority=500, destinationRanges=["199.36.153.8/31"]
        )
        vip_allow_full_1000 = vip_egress_allow(name="allow-pga-full", cidr="199.36.153.8/30", priority=1000)
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [vip_allow_narrow_400, vip_deny_narrow_500, vip_allow_full_1000, default_deny_egress(priority=65534)],
                "p1",
            ),
            [],
        )
        layered_vip_hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [vip_allow_narrow_400, vip_deny_narrow_500, default_deny_egress(priority=65534)],
            "p1",
        )
        self.assertEqual(len(layered_vip_hits), 1)
        self.assertIn("deny-all-egress (priority 65534)", layered_vip_hits[0]["excerpt"])
        self.assertNotIn("deny-pga-narrow", layered_vip_hits[0]["excerpt"])

    def test_health_check_split_allows_on_disjoint_ports_and_probe_family_denies(self):
        """Split probe-range allows opening different ports across `/23` halves
        of `130.211.0.0/22` stay flagged because no single health-check port is
        open across the entire probe range, while a deny naming probe ranges on
        `all` protocols is cleared by an allow opening every standard GKE
        health-check and NodePort TCP port (`80,443,8080,10256,30000-32767`)."""
        base_cp = [default_deny_ingress(priority=65534), control_plane_allow(priority=1000)]
        hc_35 = hc_allow(name="allow-hc-35", sourceRanges=["35.191.0.0/16"], priority=1000)
        # Half of 130.211.0.0/22 opened on tcp:80 and the other half on tcp:10256.
        hc_130_port80 = hc_allow(
            name="allow-hc-130-80", sourceRanges=["130.211.0.0/23"], ports=("80",), priority=1000
        )
        hc_130_port10256 = hc_allow(
            name="allow-hc-130-10256", sourceRanges=["130.211.2.0/23"], ports=("10256",), priority=1000
        )
        disjoint_hits = na.check_default_deny_gke_rules(
            [private_cluster()],
            [*base_cp, hc_35, hc_130_port80, hc_130_port10256],
            "p1",
            forwarding_rules=[passthrough()],
        )
        self.assertEqual(len(disjoint_hits), 1)
        self.assertIn("health-check ingress from 130.211.0.0/22", disjoint_hits[0]["excerpt"])

        # A deny naming the probe ranges on `all` protocols is cleared when
        # higher-priority allows open all standard GKE health-check and NodePort
        # TCP ports (`80`, `443`, `8080`, `10256`, `30000-32767`), without
        # demanding non-health-check TCP ports 1-65535.
        probe_deny_all = default_deny_ingress(
            name="deny-probes-all",
            priority=5000,
            sourceRanges=list(HC_RANGES),
            denied=[{"IPProtocol": "all"}],
        )
        probe_allow_hc_ports = hc_allow(
            name="allow-probes-hc-ports",
            ports=("80", "443", "8080", "10256", "30000-32767"),
            priority=1000,
        )
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [control_plane_allow(priority=1000), probe_deny_all, probe_allow_hc_ports],
                "p1",
                forwarding_rules=[passthrough()],
            ),
            [],
        )

        # Adding an unrelated `HEALTH_CHECK_NETWORKS` range (`209.85.152.0/22`)
        # to a blanket `0.0.0.0/0` deny does not disable the single-port
        # explicit health-check allow shortcut for `35.191.0.0/16` and
        # `130.211.0.0/22`.
        blanket_plus_other_hc = default_deny_ingress(
            name="deny-all-plus-legacy-hc",
            priority=65534,
            sourceRanges=["0.0.0.0/0", "209.85.152.0/22"],
        )
        self.assertEqual(
            na.check_default_deny_gke_rules(
                [private_cluster()],
                [control_plane_allow(priority=1000), blanket_plus_other_hc, hc_allow(ports=("10256",), priority=1000)],
                "p1",
                forwarding_rules=[passthrough()],
            ),
            [],
        )


class DefaultDenyMissingGkeRulesCollectTest(unittest.TestCase):
    def setUp(self):
        networking_audit.PROJECT_NUMBERS.clear()
        self.addCleanup(networking_audit.PROJECT_NUMBERS.clear)
        self.addCleanup(networking_audit.FIREWALL_READS.clear)
        self.addCleanup(networking_audit.DEFAULT_DENY_READS.clear)

    def test_single_project_target_emits_cluster_candidate_with_all_three_families(self):
        answers = project_answers(**{
            "clusters list": [private_cluster()],
            "firewall-rules list": [default_deny_ingress(), default_deny_egress()],
            "forwarding-rules list": [passthrough()],
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        found = [c for c in entry["candidates"] if c["check"] == "firewall-default-deny-missing-gke-rules"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["object"], "Cluster/us-central1-a/priv-c")
        self.assertEqual(found[0]["severity"], "major")
        self.assertIn("control-plane ingress", found[0]["excerpt"])
        self.assertIn("health-check ingress", found[0]["excerpt"])
        self.assertIn("Google API VIP egress", found[0]["excerpt"])
        self.assertIn("gcloud compute firewall-rules list --project=p1", found[0]["command"])
        self.assertIn("gcloud container clusters list --project=p1", found[0]["command"])
        self.assertIn("gcloud compute routers list --project=p1", found[0]["command"])
        self.assertIn("gcloud compute forwarding-rules list --project=p1", found[0]["command"])

    def test_shared_vpc_correlates_service_project_cluster_with_host_firewalls_and_routers(self):
        """A service-project cluster on a Shared VPC host network evaluates
        against the host's firewall rules and Cloud NAT routers."""
        svc_cluster = private_cluster(name="svc-priv", network=HOST_NETWORK)
        host_deny_in = default_deny_ingress(name="host-deny-in", network=HOST_NETWORK)
        host_deny_out = default_deny_egress(name="host-deny-out", network=HOST_NETWORK)
        per_project = {
            "host": project_answers(**{"firewall-rules list": [host_deny_in, host_deny_out]}),
            "svc": project_answers(**{
                "clusters list": [svc_cluster],
                "backend-services list": [{"name": "svc-bs", "network": HOST_NETWORK}],
            }),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        by_name = {e["name"]: e for e in manifest["clusters"]}
        found = [c for c in by_name["project/svc"]["candidates"] if c["check"] == "firewall-default-deny-missing-gke-rules"]
        self.assertEqual([c["object"] for c in found], ["Cluster/us-central1-a/svc-priv"])
        self.assertIn("host-deny-in", found[0]["excerpt"])
        self.assertIn("host-deny-out", found[0]["excerpt"])
        self.assertIn("svc-bs", found[0]["excerpt"])
        self.assertIn("gcloud compute firewall-rules list --project=host", found[0]["command"])
        self.assertIn("gcloud container clusters list --project=svc", found[0]["command"])
        self.assertIn("gcloud compute backend-services list --project=svc", found[0]["command"])

        # Adding a regional Cloud NAT router on the host VPC and higher-priority
        # allows on the host VPC clears the service project cluster.
        host_nat = {
            "name": "host-nat-r",
            "region": "projects/host/regions/us-central1",
            "network": HOST_NETWORK,
            "nats": [{"name": "host-nat"}],
        }
        host_cp_allow = control_plane_allow(network=HOST_NETWORK, priority=1000)
        host_hc_allow = hc_allow(network=HOST_NETWORK, priority=1000)
        per_project["host"] = project_answers(**{
            "firewall-rules list": [host_deny_in, host_deny_out, host_cp_allow, host_hc_allow],
            "routers list": [host_nat],
        })
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        by_name = {e["name"]: e for e in manifest["clusters"]}
        found = [c for c in by_name["project/svc"]["candidates"] if c["check"] == "firewall-default-deny-missing-gke-rules"]
        self.assertEqual(found, [])

    def test_failed_routers_or_lb_reads_record_limitations_and_suppress_false_vip_egress(self):
        """When `routers list` fails, VIP egress is not guessed as missing Cloud
        NAT and the target records `DEFAULT_DENY_ROUTERS_UNREAD_LIMITATION`; when
        `security-policies list` fails, `default_deny_gke` still reads
        `backend-services list`."""
        answers = project_answers(**{
            "clusters list": [private_cluster()],
            "firewall-rules list": [default_deny_ingress(), control_plane_allow(priority=1000), default_deny_egress()],
            "routers list": (1, "ERROR: PERMISSION_DENIED compute.routers.list"),
            "security-policies list": (1, "ERROR: PERMISSION_DENIED compute.securityPolicies.list"),
            "backend-services list": [{"name": "web-bs", "network": NETWORK}],
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        self.assertIn(networking_audit.DEFAULT_DENY_ROUTERS_UNREAD_LIMITATION, entry["limitations"])
        found = [c for c in entry["candidates"] if c["check"] == "firewall-default-deny-missing-gke-rules"]
        self.assertEqual(len(found), 1)
        self.assertIn("health-check ingress", found[0]["excerpt"])
        self.assertNotIn("Google API VIP egress", found[0]["excerpt"])
        dd_cmd = next(c for c in entry["commands"] if c["check"] == "firewall-default-deny-missing-gke-rules")
        self.assertEqual(dd_cmd["command"].count("gcloud compute firewall-rules list"), 1)
        self.assertIn("gcloud compute backend-services list --project=p1", dd_cmd["command"])

    def test_fallback_backend_services_read_preserves_elapsed_duration_in_manifest(self):
        """When `armor()` fails on `security-policies list` and `default_deny_gke`
        runs the fallback `backend-services list` read, the elapsed duration of
        that gated read is preserved on the check's `commands` record."""
        answers = project_answers(**{
            "clusters list": [private_cluster()],
            "firewall-rules list": [default_deny_ingress()],
            "security-policies list": (1, "ERROR: PERMISSION_DENIED compute.securityPolicies.list"),
            "backend-services list": [{"name": "web-bs", "network": NETWORK}],
        })
        real_read = networking_audit.read_gcloud_json

        def timed_read(cmd, warnings=None):
            parsed, error, stdout, _seconds = real_read(cmd, warnings)
            elapsed = 1.25 if "backend-services" in cmd else 0.1
            return parsed, error, stdout, elapsed

        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                patch.object(networking_audit, "read_gcloud_json", side_effect=timed_read), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        dd_cmd = next(c for c in entry["commands"] if c["check"] == "firewall-default-deny-missing-gke-rules")
        self.assertEqual(dd_cmd["duration_s"], 1.25)

    def test_shared_vpc_failed_host_reads_record_fleet_limitation_even_when_instances_failed(self):
        """When the host project's `firewall-rules list` or `routers list` fails,
        a service project records `FLEET_DEFAULT_DENY_UNREAD_LIMITATION` in its
        `limitations` even if its own `instances list` also failed."""
        svc_cluster = private_cluster(name="svc-priv", network=HOST_NETWORK)
        per_project = {
            "host": project_answers(**{"firewall-rules list": (1, "ERROR: PERMISSION_DENIED")}),
            "svc": project_answers(**{
                "clusters list": [svc_cluster],
                "instances list": (1, "ERROR: PERMISSION_DENIED"),
            }),
        }
        with patch.object(networking_audit, "get_target_projects", return_value=["host", "svc"]), \
                patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd(per_project)), \
                patch("sys.stderr", new_callable=io.StringIO):
            manifest = networking_audit.collect_fleet()
        svc_entry = {e["name"]: e for e in manifest["clusters"]}["project/svc"]
        self.assertIn(
            "firewall-default-deny-missing-gke-rules measured these clusters without the firewall, router, or load-balancer reads of 1 other project(s) whose reads failed: host",
            svc_entry["limitations"],
        )

    def test_unattributed_external_load_balancers_on_custom_vpc_record_limitation(self):
        """When forwarding rules or backend services omit `network` and
        `subnetwork` (as external load balancers do) alongside a non-`default`
        VPC cluster where health-check probes are blocked and no attributed load
        balancer exists on the network, the project target records
        `DEFAULT_DENY_UNATTRIBUTED_LB_LIMITATION`; when probes are not blocked
        (only a non-health-check deny or outranked by higher-priority probe
        allows) or an attributed load balancer already exists, the limitation is
        not recorded."""
        isolated_cluster = private_cluster(
            name="custom-priv",
            network=OTHER_NETWORK,
            subnetwork="projects/p1/regions/us-central1/subnetworks/isolated-sub",
        )
        answers = project_answers(**{
            "clusters list": [isolated_cluster],
            "firewall-rules list": [
                default_deny_ingress(network=OTHER_NETWORK),
                control_plane_allow(network=OTHER_NETWORK, priority=1000),
            ],
            "forwarding-rules list": [passthrough(name="ext-fr")],
            "backend-services list": [{"name": "ext-bs"}],
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": answers})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        self.assertEqual(
            [c for c in entry["candidates"] if c["check"] == "firewall-default-deny-missing-gke-rules"],
            [],
        )
        self.assertIn(
            "firewall-default-deny-missing-gke-rules could not attribute 2 forwarding rule(s) or backend service(s) without `network` or `subnetwork` to non-`default` VPC cluster(s) (us-central1-a/custom-priv), so confirm external load-balancer health-check coverage by hand: ext-bs, ext-fr",
            entry["limitations"],
        )

        # Case 1: Only a non-health-check INGRESS deny (e.g. GKE's exkubelet on tcp:10255) -> no limitation.
        exkubelet_only = project_answers(**{
            "clusters list": [isolated_cluster],
            "firewall-rules list": [
                default_deny_ingress(
                    name="gke-exkubelet",
                    network=OTHER_NETWORK,
                    denied=[{"IPProtocol": "tcp", "ports": ["10255"]}],
                ),
            ],
            "forwarding-rules list": [passthrough(name="ext-fr")],
            "backend-services list": [{"name": "ext-bs"}],
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": exkubelet_only})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        self.assertNotIn("could not attribute", entry.get("limitations", ""))

        # Case 2: Default-deny is outranked by higher-priority probe allows -> no limitation.
        outranked = project_answers(**{
            "clusters list": [isolated_cluster],
            "firewall-rules list": [
                default_deny_ingress(network=OTHER_NETWORK),
                control_plane_allow(network=OTHER_NETWORK, priority=1000),
                hc_allow(network=OTHER_NETWORK, priority=1000),
            ],
            "forwarding-rules list": [passthrough(name="ext-fr")],
            "backend-services list": [{"name": "ext-bs"}],
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": outranked})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        self.assertNotIn("could not attribute", entry.get("limitations", ""))

        # Case 3: An attributed load balancer already exists on the network -> finding emitted, no limitation.
        attributed = project_answers(**{
            "clusters list": [isolated_cluster],
            "firewall-rules list": [
                default_deny_ingress(network=OTHER_NETWORK),
                control_plane_allow(network=OTHER_NETWORK, priority=1000),
            ],
            "forwarding-rules list": [
                passthrough(name="ext-fr"),
                passthrough(
                    name="ilb-isolated",
                    subnetwork="projects/p1/regions/us-central1/subnetworks/isolated-sub",
                ),
            ],
            "backend-services list": [{"name": "ext-bs"}],
        })
        with patch.object(networking_audit, "run_cmd", side_effect=fake_run_cmd({"p1": attributed})), \
                patch("sys.stderr", new_callable=io.StringIO):
            entry = networking_audit.collect_project_target("p1")
        self.assertEqual(
            len([c for c in entry["candidates"] if c["check"] == "firewall-default-deny-missing-gke-rules"]),
            1,
        )
        self.assertNotIn("could not attribute", entry.get("limitations", ""))


if __name__ == "__main__":
    unittest.main()
