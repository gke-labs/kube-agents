#!/usr/bin/env python3
"""Tests for cluster_inventory_collect.py, the sweep's single-cluster inventory audit.

The `describe` fixture is a trimmed copy of a Standard cluster's
`gcloud container clusters describe --format json`; the dumps are the paged
reader's `List` pages. Every object is run through the hand-off's own
validators (`bootstrap_handoff._named`, `_malformed`, `finding_lines`), the
code that decides whether a `clusters` entry reaches the raw report."""
import io
import json
import os
import re
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)  # module-level, on purpose
os.environ.pop("CREDENTIAL_PROXY_URL", None)  # module-level, on purpose
os.environ.pop("CREDENTIAL_PROXY_EXEC_URL", None)  # module-level, on purpose
import cluster_inventory_collect as cic  # noqa: E402
import collect  # noqa: E402
import collector_run  # noqa: E402

HANDOFF_DIR = Path(__file__).resolve().parents[4] / "chat" / "scripts"
sys.path.insert(0, str(HANDOFF_DIR))
import bootstrap_handoff  # noqa: E402

PROJECT, LOCATION, CLUSTER = "demo-proj", "us-central1-a", "seeded-c"

DESCRIBE = {
    "name": CLUSTER,
    "location": LOCATION,
    "currentMasterVersion": "1.34.1-gke.1829001",
    "workloadIdentityConfig": {"workloadPool": "demo-proj.svc.id.goog"},
    "networkConfig": {"datapathProvider": "LEGACY_DATAPATH"},
    "shieldedNodes": {"enabled": False},
    "monitoringConfig": {"managedPrometheusConfig": {"enabled": True}},
    "nodePools": [
        {
            "name": "default-pool",
            "config": {"machineType": "e2-standard-4"},
            "initialNodeCount": 3,
            "autoscaling": {"enabled": True, "minNodeCount": 1, "maxNodeCount": 5},
            "management": {"autoUpgrade": False},
        }
    ],
}


def _workload(kind, ns, name, *, startup=True, ro=True, add=(), env=(), labels=None, annotations=None):
    container = {
        "name": "app",
        "securityContext": {"readOnlyRootFilesystem": ro, "capabilities": {"add": list(add)}},
        "env": [{"name": n, "value": "x"} for n in env],
    }
    if startup:
        container["startupProbe"] = {"httpGet": {"path": "/", "port": 8080}}
    item = {
        "kind": kind,
        "apiVersion": "apps/v1" if kind != "Job" else "batch/v1",
        "metadata": {"namespace": ns, "name": name, "labels": labels or {}, "annotations": annotations or {}},
        "spec": {"replicas": 2, "template": {"metadata": {"annotations": {}}, "spec": {"containers": [container]}}},
        "status": {"readyReplicas": 2},
    }
    if kind == "Job":
        item["spec"] = {"completions": 1, "template": item["spec"]["template"]}
        item["status"] = {"succeeded": 1}
    if kind == "DaemonSet":
        item["status"] = {"numberReady": 3, "desiredNumberScheduled": 3}
    return item


WORKLOADS = {
    "deployments": [
        _workload("Deployment", "shop", "checkout", startup=False, ro=False),
        _workload("Deployment", "shop", "cart", add=["NET_ADMIN", "SYS_ADMIN"], env=["GOOGLE_APPLICATION_CREDENTIALS"]),
        _workload("Deployment", "kube-system", "kube-dns", startup=False, ro=False),
        _workload("Deployment", "otel", "otel-collector", labels={"app.kubernetes.io/managed-by": "Helm"}),
    ],
    "statefulsets": [_workload("StatefulSet", "shop", "db", env=["OTEL_EXPORTER_OTLP_ENDPOINT"])],
    "daemonsets": [_workload("DaemonSet", "gke-managed-system", "node-agent", startup=False)],
    "jobs": [_workload("Job", "shop", "migrate")],
}
GOVERNANCE = {
    "namespaces": [
        {"kind": "Namespace", "metadata": {"name": n}} for n in ("shop", "otel", "kube-system", "gke-managed-system")
    ],
    "resourcequotas": [{"kind": "ResourceQuota", "metadata": {"namespace": "shop", "name": "q"}}],
    "limitranges": [],
}


def _page(items):
    return json.dumps({"items": items, "metadata": {}})


class FakeRun:
    """Answers the collector's argv like the credential proxy would."""

    def __init__(self, *, credentials_rc=0, describe=DESCRIBE, fail_kinds=(), workloads=None, governance=None):
        self.credentials_rc = credentials_rc
        self.describe = describe
        self.workloads = WORKLOADS if workloads is None else workloads
        self.governance = GOVERNANCE if governance is None else governance
        self.fail_kinds = set(fail_kinds)
        self.calls = []
        self.timeouts = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs.get("env", {}).get("KUBECONFIG")))
        self.timeouts.append(kwargs.get("timeout"))
        if argv[:4] == ["gcloud", "container", "clusters", "get-credentials"]:
            return collector_run.Run(argv, self.credentials_rc, "", "denied" if self.credentials_rc else "", 0.1)
        if argv[:4] == ["gcloud", "container", "clusters", "describe"]:
            if self.describe is None:
                return collector_run.Run(argv, 1, "", "PERMISSION_DENIED", 0.1)
            return collector_run.Run(argv, 0, json.dumps(self.describe), "", 0.1)
        if argv[:3] == ["kubectl", "get", "--raw"]:
            path = argv[3].split("?")[0]
            kind = path.rsplit("/", 1)[-1]
            if kind in self.fail_kinds:
                return collector_run.Run(argv, 1, "", "Forbidden", 0.1)
            items = self.workloads.get(kind, self.governance.get(kind, []))
            return collector_run.Run(argv, 0, _page(items), "", 0.1)
        raise AssertionError(f"unexpected command {argv}")


def _collect(**fake_kwargs):
    fake = FakeRun(**fake_kwargs)
    with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
        meta = cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=fake)
    return meta, fake


def _checks(meta, slug):
    return [f for f in meta["findings"] if f["check"] == slug]


class MetadataShape(unittest.TestCase):
    def test_object_passes_the_handoff_validators(self):
        meta, fake = _collect()
        self.assertTrue(bootstrap_handoff._named(meta))
        self.assertEqual(bootstrap_handoff._malformed(meta), [])
        self.assertEqual(bootstrap_handoff._gap_list(meta), [])
        lines = bootstrap_handoff.finding_lines(meta)
        self.assertEqual(len(lines), len(meta["findings"]))
        for line in lines:
            self.assertEqual((line["project"], line["cluster"]), (PROJECT, CLUSTER))
        # Every kubectl page ran under the per-cluster kubeconfig, never the sandbox's own context.
        kubeconfigs = {kc for argv, kc in fake.calls if argv[0] == "kubectl"}
        self.assertEqual(len(kubeconfigs), 1)
        self.assertIn(f"kubeconfig_{PROJECT}_{CLUSTER}_{LOCATION}", next(iter(kubeconfigs)))
        json.dumps(meta)

    def test_every_workload_is_listed_with_the_sop_fields(self):
        meta, _ = _collect()
        names = sorted((w["kind"], w["namespace"], w["name"]) for w in meta["workloads"])
        self.assertEqual(len(names), 7)
        self.assertIn(("Job", "shop", "migrate"), names)
        self.assertIn(("Deployment", "kube-system", "kube-dns"), names)
        by_name = {w["name"]: w for w in meta["workloads"]}
        self.assertEqual(by_name["checkout"]["replicas"], "2/2")
        self.assertEqual(by_name["migrate"]["replicas"], "1/1")
        self.assertEqual(by_name["node-agent"]["replicas"], "3/3")
        self.assertFalse(by_name["checkout"]["probes"]["startup"])
        self.assertFalse(by_name["checkout"]["security_context"]["read_only_root_fs"])
        self.assertTrue(by_name["cart"]["probes"]["startup"])
        self.assertEqual(by_name["cart"]["security_context"]["added_capabilities"], ["NET_ADMIN", "SYS_ADMIN"])
        self.assertEqual(by_name["db"]["telemetry"], "otlp")
        self.assertEqual(by_name["checkout"]["telemetry"], "none")

    def test_findings_carry_the_sop_slugs_and_skip_provider_namespaces(self):
        meta, _ = _collect()
        self.assertEqual([f["workload"] for f in _checks(meta, "probes-startup")], ["checkout"])
        self.assertEqual([f["workload"] for f in _checks(meta, "readonly-root-fs")], ["checkout"])
        # SYS_ADMIN is the first-run audits' privileged check; NET_ADMIN alone is reported.
        added = _checks(meta, "added-capabilities")
        self.assertEqual([f["workload"] for f in added], ["cart"])
        self.assertIn("NET_ADMIN", added[0]["issue"])
        self.assertNotIn("SYS_ADMIN", added[0]["issue"])
        self.assertEqual(added[0]["severity"], "high")
        self.assertEqual([f["workload"] for f in _checks(meta, "static-sa-key")], ["cart"])
        workloads_with_findings = {f["workload"] for f in meta["findings"] if f["workload"]}
        self.assertNotIn("kube-dns", workloads_with_findings)
        self.assertNotIn("node-agent", workloads_with_findings)
        for finding in meta["findings"]:
            self.assertIn(finding["area"], ("security", "reliability", "observability"))
            self.assertIn(finding["severity"], ("high", "medium", "low"))

    def test_namespace_governance_rows_and_quota_finding(self):
        meta, _ = _collect()
        rows = {r["namespace"]: r for r in meta["namespace_governance"]}
        self.assertEqual(sorted(rows), ["otel", "shop"])
        self.assertEqual(rows["shop"], {"namespace": "shop", "resource_quota": True, "limit_range": False})
        quota = {f["namespace"]: f for f in _checks(meta, "no-resourcequota")}
        self.assertEqual(sorted(quota), ["otel", "shop"])
        self.assertEqual(quota["shop"]["workload"], "")
        self.assertIn("LimitRange", quota["shop"]["issue"])
        # A namespace-scoped finding is filed against its namespace by the hand-off.
        line = [ln for ln in bootstrap_handoff.finding_lines(meta) if ln["check"] == "no-resourcequota" and ln["namespace"] == "shop"][0]
        self.assertEqual(line["object"], "shop")

    def test_topology_and_cluster_findings_from_describe(self):
        meta, _ = _collect()
        topo = meta["topology"]
        self.assertEqual(topo["k8s_version"], "1.34.1-gke.1829001")
        self.assertEqual(topo["node_pools"], [{"name": "default-pool", "machine_type": "e2-standard-4", "nodes": 3, "autoscaling": "1-5"}])
        self.assertTrue(topo["workload_identity"])
        self.assertFalse(topo["dataplane_v2"])
        self.assertEqual(topo["observability"], "self-hosted")
        self.assertEqual(topo["deployment_toolchain"], "Helm releases")
        self.assertEqual(len(_checks(meta, "shielded-nodes")), 1)
        self.assertEqual(len(_checks(meta, "datapath-provider")), 1)
        self.assertEqual(len(_checks(meta, "no-autoupgrade")), 1)
        self.assertEqual(_checks(meta, "managed-prometheus"), [])
        self.assertEqual(_checks(meta, "no-otel-collector"), [])
        self.assertEqual(bootstrap_handoff._node_pools(topo), "default-pool (e2-standard-4)")

    def test_autopilot_skips_the_standard_only_checks(self):
        describe = dict(DESCRIBE, autopilot={"enabled": True}, shieldedNodes={"enabled": False})
        meta, _ = _collect(describe=describe)
        self.assertEqual(_checks(meta, "shielded-nodes"), [])
        self.assertEqual(_checks(meta, "no-autoupgrade"), [])
        self.assertEqual(len(_checks(meta, "datapath-provider")), 1)


class Gaps(unittest.TestCase):
    def test_unreachable_cluster_is_named_with_its_gap(self):
        meta, fake = _collect(credentials_rc=1)
        self.assertTrue(bootstrap_handoff._named(meta))
        self.assertEqual(meta["workloads"], [])
        self.assertEqual(meta["namespace_governance"], [])
        self.assertEqual(len(meta["gaps"]), 1)
        self.assertIn("get-credentials", meta["gaps"][0])
        self.assertIn("denied", meta["gaps"][0])
        self.assertFalse(any(argv[0] == "kubectl" for argv, _ in fake.calls))
        # The description still answered, so the topology is there for the fleet table.
        self.assertEqual(meta["topology"]["k8s_version"], "1.34.1-gke.1829001")
        # Nothing was read from the cluster itself: no workload verdict, no finding about one.
        self.assertIsNone(meta["topology"]["observability"])
        self.assertIsNone(meta["topology"]["deployment_toolchain"])
        self.assertEqual(_checks(meta, "no-otel-collector"), [])
        self.assertEqual({f["check"] for f in meta["findings"]}, {"shielded-nodes", "datapath-provider", "no-autoupgrade"})

    def test_a_failed_describe_leaves_the_settings_unknown_not_off(self):
        meta, _ = _collect(describe=None)
        topo = meta["topology"]
        self.assertIsNone(topo["k8s_version"])
        self.assertIsNone(topo["workload_identity"])
        self.assertIsNone(topo["dataplane_v2"])
        self.assertEqual(topo["node_pools"], [])
        self.assertEqual(_checks(meta, "datapath-provider"), [])
        self.assertEqual(_checks(meta, "shielded-nodes"), [])
        self.assertEqual(bootstrap_handoff._cell(topo["dataplane_v2"]), "n/a")

    def test_a_failed_workload_dump_raises_no_collector_finding(self):
        meta, _ = _collect(fail_kinds=("deployments",))
        self.assertIsNone(meta["topology"]["observability"])
        # The namespaces were read and name no toolchain; "none observed" would be a
        # verdict on the workload dump, which was not read.
        self.assertIsNone(meta["topology"]["deployment_toolchain"])
        self.assertEqual(_checks(meta, "no-otel-collector"), [])
        self.assertEqual(_checks(meta, "probes-startup"), [])
        self.assertEqual(len(meta["namespace_governance"]), 2)

    def test_the_read_budget_bounds_the_run(self):
        # A clock that is already past the budget: no read runs, every read is
        # the budget's gap, nothing hangs.
        fake = FakeRun()
        ticks = iter([0.0] + [1000.0] * 50)
        budget = cic._Budget(seconds=cic.READ_BUDGET_SECONDS, clock=lambda: next(ticks))
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=fake, budget=budget)
        self.assertEqual(meta["workloads"], [])
        self.assertEqual([g for g in meta["gaps"] if "read budget" in g].__len__(), 2)
        self.assertEqual(fake.calls, [])
        self.assertEqual(cic.READ_BUDGET_SECONDS < cic.TERMINAL_TIMEOUT_SECONDS, True)

    def test_each_read_gets_the_time_the_budget_has_left(self):
        # A clock at 0, then 450 s into a 480 s budget: the first reads get the
        # 60 s cap, the later ones the 30 s left, and after the deadline none runs.
        fake = FakeRun()
        ticks = iter([0.0, 0.0, 0.0, 450.0, 450.0, 450.0] + [1000.0] * 50)
        budget = cic._Budget(seconds=480, clock=lambda: next(ticks))
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=fake, budget=budget)
        self.assertEqual(fake.timeouts[:2], [60, 60])
        self.assertIn(30, fake.timeouts)
        self.assertNotIn(1, fake.timeouts)

    def test_a_page_asked_for_after_the_budget_is_spent_is_the_budgets_gap(self):
        # The budget runs out inside the workload dump: the next page is not
        # asked for, and its gap names the budget, not a one-second timeout.
        fake = FakeRun()
        ticks = iter([0.0, 0.0, 0.0, 450.0, 450.0, 450.0] + [1000.0] * 50)
        budget = cic._Budget(seconds=480, clock=lambda: next(ticks))
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=fake, budget=budget)
        budget_gaps = [g for g in meta["gaps"] if "read budget" in g]
        self.assertTrue(budget_gaps, meta["gaps"])
        self.assertTrue(any(f"rc={cic.TIMEOUT_RC}" in g and "did not run" in g for g in budget_gaps), budget_gaps)
        self.assertEqual(len([argv for argv, _ in fake.calls if argv[0] == "kubectl"]), 1)

    def test_a_failed_page_gap_carries_no_continue_token(self):
        gap = cic._gap("Step 3", ["kubectl", "get", "--raw", "/apis/apps/v1/deployments?limit=500&continue=eyJ2IjoibWV0YSJ9"],
                       collector_run.Run(["kubectl"], 1, "", "boom", 0.1))
        self.assertNotIn("eyJ2", gap)
        self.assertIn("deployments", gap)

    def test_failed_dump_is_a_gap_not_a_clean_cluster(self):
        meta, _ = _collect(fail_kinds=("deployments",))
        self.assertEqual(meta["workloads"], [])
        self.assertEqual(len(meta["gaps"]), 1)
        self.assertIn("Step 3", meta["gaps"][0])
        self.assertIn("Forbidden", meta["gaps"][0])
        # The governance dump is independent and still read.
        self.assertEqual(len(meta["namespace_governance"]), 2)

    def test_failed_describe_is_a_gap_and_the_workloads_still_list(self):
        meta, _ = _collect(describe=None)
        self.assertEqual(len(meta["gaps"]), 1)
        self.assertIn("Step 2", meta["gaps"][0])
        self.assertIsNone(meta["topology"]["k8s_version"])
        self.assertEqual(len(meta["workloads"]), 7)
        self.assertEqual(_checks(meta, "shielded-nodes"), [])


    def test_failed_governance_dump_is_a_gap_and_the_workloads_still_list(self):
        meta, _ = _collect(fail_kinds=("namespaces",))
        self.assertEqual(meta["namespace_governance"], [])
        self.assertEqual(_checks(meta, "no-resourcequota"), [])
        self.assertEqual(len(meta["workloads"]), 7)
        self.assertEqual(len(meta["gaps"]), 1)
        self.assertIn("Step 3", meta["gaps"][0])
        self.assertIn("namespaces", meta["gaps"][0])

    def test_describe_that_is_not_an_object_is_a_gap(self):
        meta, _ = _collect(describe=["not", "an", "object"])
        self.assertEqual(len(meta["gaps"]), 1)
        self.assertIn("not a JSON object", meta["gaps"][0])
        self.assertIsNone(meta["topology"]["k8s_version"])
        self.assertEqual(len(meta["workloads"]), 7)


class ClusterLevelSlugs(unittest.TestCase):
    def test_managed_prometheus_off_and_no_collector_raise_their_slugs(self):
        describe = dict(DESCRIBE, monitoringConfig={"managedPrometheusConfig": {"enabled": False}})
        no_otel = {k: [w for w in v if "otel" not in w["metadata"]["name"]] for k, v in WORKLOADS.items()}
        fake = FakeRun(describe=describe)
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.dict(WORKLOADS, no_otel), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=fake)
        self.assertEqual(meta["topology"]["observability"], "none")
        self.assertEqual(len(_checks(meta, "managed-prometheus")), 1)
        self.assertEqual(len(_checks(meta, "no-otel-collector")), 1)
        for f in _checks(meta, "managed-prometheus") + _checks(meta, "no-otel-collector"):
            self.assertEqual((f["area"], f["namespace"], f["workload"]), ("observability", "", ""))

    def test_object_names_its_project_location_and_cluster(self):
        meta, _ = _collect()
        self.assertEqual((meta["project"], meta["location"], meta["cluster"]), (PROJECT, LOCATION, CLUSTER))


class SweepFile(unittest.TestCase):
    def test_the_path_format_is_the_hand_offs(self):
        self.assertEqual(cic.SWEEP_DIR, bootstrap_handoff.SWEEP_DIR)
        self.assertEqual(cic.SWEEP_FILE_FORMAT, bootstrap_handoff.SWEEP_FILE_FORMAT)
        self.assertEqual(cic.SWEEP_FILE_STAMP_AT, bootstrap_handoff.SWEEP_FILE_STAMP_AT)
        self.assertEqual(cic.SWEEP_FILE_STAMP_SWEEP, bootstrap_handoff.SWEEP_FILE_STAMP_SWEEP)
        self.assertEqual(cic.SWEEP_FILE_MAX_BYTES, bootstrap_handoff.SWEEP_FILE_MAX_BYTES)
        self.assertEqual(
            str(cic.sweep_file_path(PROJECT, LOCATION, CLUSTER)), bootstrap_handoff.sweep_file_path(PROJECT, LOCATION, CLUSTER)
        )

    def test_an_object_past_the_cap_is_cut_to_fit_with_a_gap(self):
        # A cluster with thousands of Jobs: the reader refuses a file over the
        # cap whole, so the workload list is cut from the end and the gap says so.
        meta, _ = _collect()
        row = dict(meta["workloads"][0])
        meta["workloads"] = [dict(row, name=f"job-{i:05d}") for i in range(12000)]
        finding = dict(meta["findings"][0]) if meta["findings"] else {"check": "x", "issue": "y", "recommendation": "z"}
        meta["findings"] = [dict(finding, workload=f"job-{i:05d}") for i in range(1200)]
        self.assertGreater(len(cic.serialise(meta).encode()), cic.SWEEP_FILE_MAX_BYTES)
        text = cic.fit_to_cap(meta)
        self.assertLessEqual(len(text.encode("utf-8")), cic.SWEEP_FILE_MAX_BYTES)
        self.assertEqual(json.loads(text), meta)
        self.assertGreater(len(meta["workloads"]), 0)
        self.assertEqual(len(meta["findings"]), 1200)
        [gap] = [g for g in meta["gaps"] if g.startswith("workloads: ")]
        self.assertIn(f"of 12000 cut from the end so the file fits the hand-off's cap of {cic.SWEEP_FILE_MAX_BYTES} bytes", gap)
        self.assertEqual(int(gap.split()[1]), 12000 - len(meta["workloads"]))

    def test_an_object_under_the_cap_is_written_whole_and_compact(self):
        meta, _ = _collect()
        before = json.loads(json.dumps(meta))
        text = cic.fit_to_cap(meta)
        self.assertEqual(meta, before)
        self.assertEqual(text.count("\n"), 1)
        self.assertEqual(json.loads(text), before)

    def test_main_writes_the_stamped_object_for_the_hand_off(self):
        fake = FakeRun()
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake), \
                patch.dict(os.environ, {cic.SWEEP_CARD_ENV: "t_sweep1"}), redirect_stderr(io.StringIO()):
            sweep_dir = Path(tmp) / "INVENTORY.sweep"
            rc = cic.main(["--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER, "--sweep-dir", str(sweep_dir)])
            written = json.loads((sweep_dir / f"{PROJECT}__{LOCATION}__{CLUSTER}.json").read_text(encoding="utf-8"))
            leftovers = [p.name for p in sweep_dir.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(rc, 0)
        self.assertEqual(leftovers, [])
        self.assertEqual(written["sweep_id"], "t_sweep1")
        self.assertIsInstance(written["collected_at"], int)
        self.assertEqual(len(written["workloads"]), 7)
        self.assertTrue(bootstrap_handoff._named(written))
        self.assertEqual(bootstrap_handoff._malformed(written), [])
        # The hand-off takes it as this sweep's audit.
        obj, why = bootstrap_handoff._collected_audit(
            json.dumps(written).encode(), {"project": PROJECT, "location": LOCATION, "cluster": CLUSTER}, "t_sweep1", written["collected_at"] - 5
        )
        self.assertEqual(why, "")
        self.assertEqual(obj["cluster"], CLUSTER)

    def test_sweep_id_comes_from_the_flag_or_the_card_environment(self):
        fake = FakeRun()
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake), \
                patch.dict(os.environ, {cic.SWEEP_CARD_ENV: "t_env"}), redirect_stderr(io.StringIO()):
            sweep_dir = Path(tmp) / "sweep"
            cic.main(["--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER, "--sweep-dir", str(sweep_dir), "--sweep-id", "t_flag"])
            written = json.loads((sweep_dir / f"{PROJECT}__{LOCATION}__{CLUSTER}.json").read_text(encoding="utf-8"))
        self.assertEqual(written["sweep_id"], "t_flag")
        # Neither the flag nor the environment: argparse refuses before any read.
        fake2 = FakeRun()
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake2), \
                patch.dict(os.environ, {cic.SWEEP_CARD_ENV: ""}), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cic.main(["--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER, "--sweep-dir", str(Path(tmp) / "sweep")])
        self.assertEqual(fake2.calls, [])

    def test_a_card_from_the_environment_that_is_not_a_bare_name_is_refused(self):
        fake = FakeRun()
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake), \
                patch.dict(os.environ, {cic.SWEEP_CARD_ENV: "../t card"}), redirect_stderr(io.StringIO()):
            sweep_dir = Path(tmp) / "sweep"
            with self.assertRaises(SystemExit):
                cic.main(["--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER, "--sweep-dir", str(sweep_dir)])
            self.assertFalse(sweep_dir.exists())
        self.assertEqual(fake.calls, [])

    def test_an_identity_that_is_not_a_bare_name_is_refused_before_any_read(self):
        fake = FakeRun()
        with patch.object(cic, "default_run", fake), redirect_stderr(io.StringIO()):
            # --sweep-id is given, so the only refusal left is the bare-name guard's.
            for argv in (["--project", "p/q", "--location", LOCATION, "--cluster", CLUSTER, "--sweep-id", "t_sweep1"],
                         ["--project", PROJECT, "--location", LOCATION, "--cluster", "../x", "--sweep-id", "t_sweep1"]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit):
                    cic.main(argv)
        self.assertEqual(fake.calls, [])
        self.assertEqual(cic.IDENTITY_COMPONENT_RE.pattern, bootstrap_handoff.IDENTITY_COMPONENT_RE.pattern)

    def test_an_unwritable_sweep_dir_is_a_gap_and_the_object_still_prints(self):
        fake = FakeRun()
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake), \
                redirect_stderr(io.StringIO()):
            blocked = Path(tmp) / "blocked"
            blocked.write_text("a file, not a directory")
            out = Path(tmp) / "meta.json"
            rc = cic.main(["--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER, "--sweep-dir", str(blocked), "--out", str(out), "--sweep-id", "t_sweep1"])
            meta = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertTrue(any("could not write" in g for g in meta["gaps"]))


class Cli(unittest.TestCase):
    def test_main_writes_the_object_to_out_and_exits_zero(self):
        fake = FakeRun()
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake), redirect_stderr(io.StringIO()) as err:
            out = Path(tmp) / "meta.json"
            rc = cic.main(["--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER, "--out", str(out), "--sweep-dir", str(Path(tmp) / "sweep"), "--sweep-id", "t_sweep1"])
            self.assertEqual(rc, 0)
            meta = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(meta["cluster"], CLUSTER)
        self.assertIn("7 workload(s)", err.getvalue())


    def test_main_exits_zero_when_the_cluster_is_unreachable(self):
        fake = FakeRun(credentials_rc=1)
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake), \
                patch.dict(os.environ, {cic.SWEEP_CARD_ENV: "t_sweep1"}), redirect_stderr(io.StringIO()) as err:
            out = Path(tmp) / "meta.json"
            rc = cic.main(["--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER, "--out", str(out), "--sweep-dir", str(Path(tmp) / "sweep"), "--sweep-id", "t_sweep1"])
            meta = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(meta["gaps"]), 1)
        self.assertIn("1 gap(s)", err.getvalue())


def _record_main(argv, fake=None):
    """``main(argv)``'s stdout, return code and the sweep dir it was given none of."""
    fake = fake or FakeRun()
    out = io.StringIO()
    with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", fake), \
            patch.object(cic, "SWEEP_DIR", str(Path(tmp) / "INVENTORY.sweep")), patch.dict(os.environ, {cic.SWEEP_CARD_ENV: "t_card"}), \
            patch("sys.stdout", out), redirect_stderr(io.StringIO()):
        rc = cic.main(argv)
        swept = (Path(tmp) / "INVENTORY.sweep").exists()
    return out.getvalue(), rc, swept, fake



def _split(manifest):
    """A merge manifest as (collected entries by name, gate-failed reasons by name)."""
    collected = {e["name"]: e for e in manifest["clusters"] if e["outcome"] == "collected"}
    failed = {e["name"]: e["error"] for e in manifest["clusters"] if e["outcome"] == "gate-failed"}
    return collected, failed

RECORD_ARGV = ["--record", "--project", PROJECT, "--location", LOCATION, "--cluster", CLUSTER]
TARGET = f"{PROJECT}/{LOCATION}/{CLUSTER}"


class ProfileRecord(unittest.TestCase):
    """`--record` (a child) and `--merge-records` (the parent), #5623."""

    def test_record_prints_one_sealed_line_and_writes_no_sweep_file(self):
        text, rc, swept, _ = _record_main(RECORD_ARGV)
        self.assertEqual(rc, 0)
        self.assertFalse(swept)
        [line] = text.splitlines()
        self.assertTrue(line.startswith(cic.RECORD_PREFIX))
        inventory, reason = cic.parse_record(line[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")
        meta, _ = _collect()
        want = {k: v for k, v in json.loads(json.dumps(meta)).items() if k in cic.RECORD_INVENTORY_KEYS}
        rank = {sev: i for i, sev in enumerate(cic.SEVERITY_ORDER)}
        grade = {sev: i for i, sev in enumerate((cic.DOCUMENT_CRITICAL, cic.DOCUMENT_MAJOR, cic.DOCUMENT_MINOR))}
        want["findings"] = sorted(
            ({k: v for k, v in f.items() if k != "recommendation"} for f in want["findings"]),
            key=lambda f: (grade[cic.candidate_severity(f)], rank[f["severity"]]),
        )
        coverage = inventory.pop("coverage")
        self.assertEqual(inventory, want)
        # Every read answered on this Standard cluster: each check ran, on the read that decided it.
        self.assertEqual([e["check"] for e in coverage["run"]], list(cic.ROSTER))
        self.assertEqual((coverage["not_applicable"], coverage["unevaluated"]), ([], []))
        by_check = {e["check"]: e for e in coverage["run"]}
        self.assertTrue(by_check["shielded-nodes"]["command"].startswith("gcloud container clusters describe"))
        self.assertIn("deployments", by_check["probes-startup"]["command"])
        self.assertIn("resourcequotas", by_check["no-resourcequota"]["command"])
        self.assertEqual(by_check["no-otel-collector"]["command"], by_check["probes-startup"]["command"])
        self.assertNotEqual(inventory["findings"], meta["findings"], "the fixture should exercise the severity order")
        # The parent's object is the hand-off's: the same validators take it.
        self.assertTrue(bootstrap_handoff._named(inventory))
        self.assertEqual(bootstrap_handoff._malformed(inventory), [])

    def test_record_takes_no_file_flag(self):
        for extra in (["--out", "x.json"], ["--sweep-dir", "d"], ["--sweep-id", "t_x"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                _record_main(RECORD_ARGV + extra)

    def test_record_needs_its_cluster(self):
        with self.assertRaises(SystemExit):
            _record_main(["--record", "--project", PROJECT, "--location", LOCATION])

    def test_record_text_is_redacted_and_escaped_before_its_seal(self):
        token = "ghp" + "_" + "A" * 36  # built here, so no token shape sits in the source
        meta, _ = _collect()
        meta["findings"][0]["workload"] = f"app-{token}"
        meta["findings"][0]["issue"] = "a <!-- hidden --> note"
        line = cic.seal_record(cic.inventory_record(meta))
        self.assertNotIn(token, line)
        self.assertNotIn("<!--", line)
        inventory, reason = cic.parse_record(line[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")
        self.assertTrue(any("[redacted" in f["workload"] for f in inventory["findings"]))

    def test_a_record_past_the_cap_is_cut_to_fit_with_a_gap(self):
        meta, _ = _collect()
        row = dict(meta["findings"][0])
        meta["findings"] = [dict(row, workload=f"job-{i:05d}") for i in range(2000)]
        line = cic.seal_record(cic.inventory_record(meta))
        self.assertLessEqual(len(line[len(cic.RECORD_PREFIX):].encode()), cic.RECORD_MAX_BYTES)
        inventory, reason = cic.parse_record(line[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")
        [gap] = [g for g in inventory["gaps"] if g.startswith("findings: ")]
        self.assertIn("so the record fits a child's result's cap", gap)

    def test_a_cut_record_keeps_its_most_severe_findings(self):
        meta, _ = _collect()
        base = dict(meta["findings"][0])
        low = [dict(base, severity=cic.SEVERITY_LOW, workload=f"low-{i:05d}") for i in range(1500)]
        high = [dict(base, severity=cic.SEVERITY_HIGH, workload=f"high-{i}") for i in range(3)]
        meta["workloads"] = []
        meta["findings"] = low + high  # the collector appends credential findings last
        inventory, reason = cic.parse_record(cic.seal_record(cic.inventory_record(meta))[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")
        kept = inventory["findings"]
        self.assertLess(len(kept), len(low) + len(high))
        self.assertEqual([f["workload"] for f in kept[:3]], ["high-0", "high-1", "high-2"])
        [gap] = [g for g in inventory["gaps"] if g.startswith("findings: ")]
        self.assertEqual(int(gap.split()[1]), len(low) + len(high) - len(kept))

    def test_a_cut_record_keeps_a_critical_finding_ahead_of_major_ones(self):
        meta, _ = _collect()
        base = dict(meta["findings"][0])
        major = [dict(base, check="added-capabilities", severity=cic.SEVERITY_HIGH, workload=f"cap-{i:05d}") for i in range(1500)]
        critical = [dict(base, check=cic.CHECK_STATIC_SA_KEY, severity=cic.SEVERITY_HIGH, workload=f"key-{i}") for i in range(3)]
        meta["workloads"] = []
        meta["findings"] = major + critical  # static-key findings come after the workload findings
        inventory, reason = cic.parse_record(cic.seal_record(cic.inventory_record(meta))[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")
        kept = inventory["findings"]
        self.assertLess(len(kept), len(major) + len(critical))
        self.assertEqual([f["workload"] for f in kept[:3]], ["key-0", "key-1", "key-2"])

    def test_a_record_too_long_to_cut_prints_nothing_and_says_why(self):
        huge = dict(DESCRIBE, nodePools=[dict(DESCRIBE["nodePools"][0], name=f"pool-{i:05d}") for i in range(3000)])
        err = io.StringIO()
        out = io.StringIO()
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), patch.object(cic, "default_run", FakeRun(describe=huge)), \
                patch("sys.stdout", out), redirect_stderr(err):
            rc = cic.main(RECORD_ARGV)
        self.assertEqual(rc, cic.EXIT_RECORD_TOO_LONG)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("no record printed", err.getvalue())

    def test_coverage_counts_only_checks_whose_reads_answered(self):
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=FakeRun(fail_kinds={"resourcequotas"}), reads=reads)
        coverage = cic.check_coverage(reads)
        self.assertEqual(coverage["unevaluated"], [{"check": "no-resourcequota", "reason": "the governance read did not answer (see the gaps)"}])
        self.assertEqual(len(coverage["run"]), len(cic.ROSTER) - 1)
        self.assertEqual(reads[cic.READ_GOVERNANCE]["ok"], False)

    def test_coverage_with_no_credentials_runs_only_the_topology_checks(self):
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=FakeRun(credentials_rc=1), reads=reads)
        coverage = cic.check_coverage(reads)
        self.assertEqual({e["check"] for e in coverage["run"]}, {"shielded-nodes", "datapath-provider", "managed-prometheus", "no-autoupgrade"})
        self.assertNotIn(cic.READ_WORKLOADS, reads)

    def test_autopilot_takes_the_node_checks_out_as_not_applicable(self):
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=FakeRun(describe=dict(DESCRIBE, autopilot={"enabled": True})), reads=reads)
        coverage = cic.check_coverage(reads)
        self.assertEqual([e["check"] for e in coverage["not_applicable"]], list(cic.STANDARD_ONLY_CHECKS))

    def test_a_coverage_that_misstates_a_check_is_refused(self):
        meta, _ = _collect()
        good = cic.check_coverage({n: {"command": "c", "rc": 0, "ok": True} for n in (cic.READ_TOPOLOGY, cic.READ_WORKLOADS, cic.READ_GOVERNANCE)})
        for name, coverage in (
            ("a check missing", {**good, "run": good["run"][1:]}),
            ("a check twice", {**good, "unevaluated": [{"check": good["run"][0]["check"], "reason": "x"}]}),
            ("a failed read counted as run", {**good, "run": [{**good["run"][0], "rc": 1}] + good["run"][1:]}),
            ("an unknown part", {**good, "skipped": []}),
        ):
            with self.subTest(name):
                line = cic.seal_record(cic.inventory_record(meta, coverage))
                inventory, reason = cic.parse_record(line[len(cic.RECORD_PREFIX):], TARGET)
                self.assertIsNone(inventory)
                self.assertIn("coverage", reason)

    def test_a_cut_record_counts_its_coverage_in_the_budget(self):
        meta, _ = _collect()
        row = dict(meta["findings"][0])
        meta["findings"] = [dict(row, workload=f"job-{i:05d}") for i in range(2000)]
        long_command = "kubectl get --raw /apis/apps/v1/deployments?limit=500 " + "x" * 600
        reads = {n: {"command": long_command, "rc": 0, "ok": True} for n in (cic.READ_TOPOLOGY, cic.READ_WORKLOADS, cic.READ_GOVERNANCE)}
        line = cic.seal_record(cic.inventory_record(meta, cic.check_coverage(reads)))
        self.assertLessEqual(len(line[len(cic.RECORD_PREFIX):].encode()), cic.RECORD_MAX_BYTES)
        inventory, reason = cic.parse_record(line[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")
        self.assertTrue(any(g.startswith("findings: ") for g in inventory["gaps"]))

    def test_an_unreachable_cluster_is_a_record_with_its_gap(self):
        text, rc, _, _ = _record_main(RECORD_ARGV, FakeRun(credentials_rc=1))
        self.assertEqual(rc, 0)
        inventory, reason = cic.parse_record(text.strip()[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")
        self.assertEqual(len(inventory["gaps"]), 1)

    def test_the_merge_takes_one_good_record_per_cluster_and_gaps_the_rest(self):
        meta, _ = _collect()
        good = cic.seal_record(cic.inventory_record(meta))
        other = cic.seal_record(cic.inventory_record(dict(meta, cluster="other-c")))
        changed = good.replace(f'"cluster":"{CLUSTER}"', '"cluster":"seeded-d"', 1)
        self.assertNotEqual(changed, good)
        t = lambda name: f"{PROJECT}/{LOCATION}/{name}"  # noqa: E731
        merged = cic.merge_records([
            (t("ok"), "The line above is the record.\n" + cic.seal_record(cic.inventory_record(dict(meta, cluster="ok"))) + "\nDone."),
            (t("none"), "I could not run it."),
            (t("two"), good + "\n" + good),
            (t("wrong"), other),
            (t(CLUSTER), changed),
            (t("cut"), good[: len(good) // 2]),
        ])
        self.assertEqual(merged["audit"], "onboarding")
        collected, failed = _split(merged)
        self.assertEqual(list(collected), [t("ok")])
        self.assertEqual(failed, {
            t("none"): "the child's result carried no record",
            t("two"): "the child's result carried 2 records, not one",
            t("wrong"): "the record names another cluster than the one its child was delegated",
            t(CLUSTER): "the record failed its digest check (changed or cut short on the way)",
            t("cut"): "the record is not JSON (cut short on the way?)",
        })

    def test_a_collected_entry_carries_the_reads_that_ran_and_their_findings(self):
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=FakeRun(fail_kinds={"resourcequotas"}), reads=reads)
        line = cic.seal_record(cic.inventory_record(meta, cic.check_coverage(reads)))
        [entry] = cic.merge_records([(TARGET, line)])["clusters"]
        self.assertEqual(entry["outcome"], "collected")
        self.assertNotIn("no-resourcequota", [c["check"] for c in entry["commands"]])
        self.assertEqual([c["check"] for c in entry["checks_unevaluated"]], ["no-resourcequota"])
        self.assertTrue(all(c["rc"] == 0 for c in entry["commands"]))
        self.assertIn("governance", entry["limitations"].lower() + entry["checks_unevaluated"][0]["reason"])
        self.assertTrue(entry["candidates"])
        commands = {c["check"]: c["command"] for c in entry["commands"]}
        for candidate in entry["candidates"]:
            self.assertEqual(candidate["command"], commands[candidate["check"]])
            self.assertEqual(candidate["cluster"], TARGET)
        severities = {c["check"]: c["severity"] for c in entry["candidates"]}
        self.assertEqual(severities["static-sa-key"], "critical")
        self.assertEqual(severities["added-capabilities"], "major")
        self.assertEqual(severities["probes-startup"], "minor")
        self.assertTrue(entry["notes"].startswith("GKE 1.34"))

    def test_two_results_for_one_cluster_count_as_neither(self):
        meta, _ = _collect()
        good = cic.seal_record(cic.inventory_record(meta))
        merged = cic.merge_records([(TARGET, good), (TARGET, good)])
        self.assertEqual(_split(merged), ({}, {TARGET: "the parent holds two results for this cluster"}))

    def test_a_resealed_record_of_the_wrong_shape_is_refused(self):
        meta, _ = _collect()
        body = cic.inventory_record(meta)
        for name, broken in (
            ("extra key", {**body, "note": "x"}),
            ("extra inventory key", {**body, "inventory": {**body["inventory"], "sweep_id": "t"}}),
            ("inventory names another cluster", {**body, "inventory": {**body["inventory"], "cluster": "other"}}),
            ("findings not objects", {**body, "inventory": {**body["inventory"], "findings": ["x"]}}),
            ("gaps not text", {**body, "inventory": {**body["inventory"], "gaps": [1]}}),
            ("old version", {**body, "version": 0}),
            # A version-1 child carried the rows and no finding's kind or pool.
            ("version 1", {**body, "version": 1}),
            ("version 1's rows", {**body, "inventory": {**body["inventory"], "workloads": [], "namespace_governance": []}}),
        ):
            with self.subTest(name):
                inventory, reason = cic.parse_record(cic.seal_record(broken)[len(cic.RECORD_PREFIX):], TARGET)
                self.assertIsNone(inventory)
                self.assertTrue(reason)

    def test_merge_records_reads_no_cluster_and_prints_the_merge(self):
        meta, _ = _collect()
        with TemporaryDirectory() as tmp:
            saved = Path(tmp) / "child.txt"
            saved.write_text(cic.seal_record(cic.inventory_record(meta)) + "\n", encoding="utf-8")
            text, rc, swept, fake = _record_main(["--merge-records", f"{TARGET}={saved}", f"{PROJECT}/{LOCATION}/gone={Path(tmp) / 'missing.txt'}"])
        self.assertEqual(rc, 0)
        self.assertFalse(swept)
        self.assertEqual(fake.calls, [])
        merged = json.loads(text)
        collected, failed = _split(merged)
        self.assertEqual(list(collected), [TARGET])
        self.assertEqual(failed, {f"{PROJECT}/{LOCATION}/gone": "the child's result carried no record"})

    def test_the_allowlist_entry_is_this_record_in_its_exact_form(self):
        """verbatim-results.json returns `--record`'s line verbatim only in
        the form the onboarding prompt gives, with the names the argument
        guard takes; a file flag or anything appended takes it off the list."""
        entries = json.loads((Path(__file__).parent / "verbatim-results.json").read_text())["commands"]
        [entry] = [e for e in entries if e["script"].endswith("/cluster_inventory_collect.py")]
        self.assertEqual((entry["flag"], entry["prefix"]), ("--record", cic.RECORD_PREFIX))
        name = cic.IDENTITY_COMPONENT_RE.pattern
        self.assertEqual(entry["args"], f"--record --project {name} --location {name} --cluster {name}")
        exact = re.compile(f"(?:{entry['args']})")
        self.assertTrue(exact.fullmatch(" ".join(RECORD_ARGV)))
        for argv in (RECORD_ARGV + ["--out", "x"], RECORD_ARGV[1:] + ["--record"], ["--merge-records", f"{TARGET}=f"]):
            with self.subTest(argv=argv):
                self.assertIsNone(exact.fullmatch(" ".join(argv)))

    def test_the_roster_is_the_onboarding_streams(self):
        import audit_report  # noqa: PLC0415
        self.assertEqual(cic.ROSTER, audit_report.AUDITS[cic.MANIFEST_AUDIT].checks)
        self.assertEqual(set(cic.CHECK_READS), set(cic.ROSTER))
        self.assertLessEqual(
            {cic.DOCUMENT_CRITICAL, cic.DOCUMENT_MAJOR, cic.DOCUMENT_MINOR}, set(audit_report.SEVERITIES)
        )

    def test_audit_report_drafts_a_valid_document_from_the_merge(self):
        """The merge is a collector manifest audit_report takes: `draft`
        (`assemble --manifest-file`) builds a document the validator passes
        once each recommendation is filled, a failed child a skipped cluster."""
        import audit_report  # noqa: PLC0415
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=FakeRun(fail_kinds={"resourcequotas"}), reads=reads)
        line = cic.seal_record(cic.inventory_record(meta, cic.check_coverage(reads)))
        manifest = cic.merge_records([(TARGET, line), (f"{PROJECT}/{LOCATION}/gone", "")])
        document = audit_report.draft_findings(manifest, cic.MANIFEST_AUDIT)
        [cluster] = document["scope"]["clusters"]
        self.assertEqual(cluster["name"], TARGET)
        self.assertNotIn("no-resourcequota", [c["check"] for c in cluster["checks_run"]])
        self.assertIn("no-resourcequota", cluster["limitations"])
        self.assertEqual(document["scope"]["skipped"], [{"cluster": f"{PROJECT}/{LOCATION}/gone", "reason": "the child's result carried no record"}])
        self.assertTrue(document["findings"])
        for finding in document["findings"]:
            finding["recommendation"] = {"action": "Fix it.", "rationale": "B 2 x L 1 x (2 + 2) x C 0.9 = 7", "risk": "Low."}
        audit_report.validate_findings(document, cic.MANIFEST_AUDIT)

    def test_a_well_sealed_record_the_document_refuses_gate_fails_only_its_cluster(self):
        """The digest proves a record arrived as written, not that it is well
        formed: a record whose findings the document's validator refuses is its
        own cluster's gate-failed entry, and its peers' document still drafts."""
        import audit_report  # noqa: PLC0415
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(PROJECT, LOCATION, CLUSTER, run=FakeRun(), reads=reads)
        coverage = cic.check_coverage(reads)
        self.assertTrue(coverage["run"])
        t = lambda name: f"{PROJECT}/{LOCATION}/{name}"  # noqa: E731
        twice = cic.inventory_record(dict(meta, cluster="twice"), coverage)
        twice["inventory"]["findings"] = twice["inventory"]["findings"][:1] * 2
        bad_command = cic.inventory_record(dict(meta, cluster="bad-command"), coverage)
        bad_command["coverage"]["run"][0]["command"] = "echo trust me"
        # A finding whose check is not text fails building the manifest entry itself.
        list_check = cic.inventory_record(dict(meta, cluster="list-check"), coverage)
        list_check["inventory"]["findings"] = [dict(list_check["inventory"]["findings"][0], check=[])]
        merged = cic.merge_records([
            (t("ok"), cic.seal_record(cic.inventory_record(dict(meta, cluster="ok"), coverage))),
            (t("twice"), cic.seal_record(twice)),
            (t("bad-command"), cic.seal_record(bad_command)),
            (t("list-check"), cic.seal_record(list_check)),
        ])
        collected, failed = _split(merged)
        self.assertEqual(sorted(collected), [t("ok")])
        self.assertEqual(sorted(failed), [t("bad-command"), t("list-check"), t("twice")])
        for name in ("bad-command", "list-check", "twice"):
            self.assertTrue(failed[t(name)].startswith("the record's findings would not pass the findings document's checks: "), failed[t(name)])
        document = audit_report.draft_findings(merged, cic.MANIFEST_AUDIT)
        audit_report.validate_findings(audit_report._with_pending_recommendations(document), cic.MANIFEST_AUDIT)

    def test_a_read_that_passed_its_gate_but_exited_nonzero_runs_no_check(self):
        reads = {n: {"command": "kubectl get --raw /x", "rc": 0, "ok": True} for n in (cic.READ_TOPOLOGY, cic.READ_WORKLOADS, cic.READ_GOVERNANCE)}
        reads[cic.READ_GOVERNANCE]["rc"] = 1
        coverage = cic.check_coverage(reads)
        self.assertEqual(coverage["unevaluated"], [{"check": "no-resourcequota", "reason": "the governance read did not answer (see the gaps)"}])
        meta, _ = _collect()
        inventory, reason = cic.parse_record(cic.seal_record(cic.inventory_record(meta, coverage))[len(cic.RECORD_PREFIX):], TARGET)
        self.assertEqual(reason, "")

    def test_merge_records_out_writes_the_manifest_whole_or_not_at_all(self):
        meta, _ = _collect()
        with TemporaryDirectory() as tmp:
            saved = Path(tmp) / "child.txt"
            saved.write_text(cic.seal_record(cic.inventory_record(meta)) + "\n", encoding="utf-8")
            out = Path(tmp) / "manifest.json"
            text, rc, _, _ = _record_main(["--merge-records", f"{TARGET}={saved}", "--out", str(out)])
            self.assertEqual((rc, text), (0, ""))
            self.assertEqual(json.loads(out.read_text())["audit"], "onboarding")
            self.assertEqual([p.name for p in Path(tmp).iterdir() if p.name.endswith(".tmp")], [])
            blocked = Path(tmp) / "blocked"
            blocked.write_text("a file, not a directory")
            text, rc, _, _ = _record_main(["--merge-records", f"{TARGET}={saved}", "--out", str(blocked / "manifest.json")])
            self.assertEqual((rc, text), (cic.EXIT_WRITE_FAILED, ""))
            self.assertFalse((blocked / "manifest.json").exists())

    def test_a_candidates_impact_is_its_area_not_its_issue_again(self):
        meta, _ = _collect()
        [entry] = cic.merge_records([(TARGET, cic.seal_record(cic.inventory_record(meta, cic.check_coverage(
            {n: {"command": "kubectl get --raw /x", "rc": 0, "ok": True} for n in (cic.READ_TOPOLOGY, cic.READ_WORKLOADS, cic.READ_GOVERNANCE)}
        ))))])["clusters"]
        for candidate in entry["candidates"]:
            self.assertNotEqual(candidate["impact"], candidate["excerpt"])
            self.assertIn(candidate["impact"], cic.AREA_IMPACT.values())

    def test_merge_records_takes_no_other_flag_and_only_target_file_pairs(self):
        for argv in (
            ["--merge-records", f"{TARGET}=f", "--project", PROJECT],
            ["--merge-records", "not-a-target=f"],
            ["--merge-records", f"{TARGET}"],
            ["--merge-records", f"{TARGET}=f", "--record"],
        ):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                _record_main(argv)

    def test_two_pools_and_a_cross_kind_name_clash_draft_a_valid_document(self):
        """Two node pools with auto-upgrade off, and a Deployment and a Job of
        one name in one namespace, are four findings with four ids: the
        validator refuses a whole document over an id derived twice."""
        import audit_report  # noqa: PLC0415
        pool = DESCRIBE["nodePools"][0]
        describe = dict(DESCRIBE, nodePools=[dict(pool, name="pool-a"), dict(pool, name="pool-b")])
        workloads = {
            "deployments": [_workload("Deployment", "shop", "web", startup=False)],
            "jobs": [_workload("Job", "shop", "web", startup=False)],
        }
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(
                PROJECT, LOCATION, CLUSTER, run=FakeRun(describe=describe, workloads=workloads), reads=reads
            )
        line = cic.seal_record(cic.inventory_record(meta, cic.check_coverage(reads)))
        manifest = cic.merge_records([(TARGET, line)])
        document = audit_report.draft_findings(manifest, cic.MANIFEST_AUDIT)
        for finding in document["findings"]:
            finding["recommendation"] = {"action": "Fix it.", "rationale": "B 2 x L 1 x (2 + 2) x C 0.9 = 7", "risk": "Low."}
        audit_report.validate_findings(document, cic.MANIFEST_AUDIT)
        objects = sorted(f["object"] for f in document["findings"] if f["check"] in ("no-autoupgrade", "probes-startup"))
        self.assertEqual(objects, ["Deployment/web", "Job/web", "NodePool/pool-a", "NodePool/pool-b"])
        rows = sorted(
            audit_report.summary_row(f, cic.MANIFEST_AUDIT) for f in document["findings"] if f["check"] == "no-autoupgrade"
        )
        self.assertEqual([r.split(": ", 1)[1] for r in rows], [
            "pool-a node pool has auto-upgrade off", "pool-b node pool has auto-upgrade off",
        ])
        probes = [audit_report.summary_row(f, cic.MANIFEST_AUDIT) for f in document["findings"] if f["check"] == "probes-startup"]
        self.assertEqual([r.split(": ", 1)[1] for r in probes], ["web has no startup probe"] * 2)

    def _many_namespaces_entry(self, count):
        """The merge's entry for a cluster of ``count`` namespaces, each with
        no quota and a NET_ADMIN Deployment: a high finding and a low one each."""
        namespaces = [f"team-{i:04d}" for i in range(count)]
        workloads = {"deployments": [_workload("Deployment", ns, "app", add=["NET_ADMIN"]) for ns in namespaces]}
        governance = {"namespaces": [{"kind": "Namespace", "metadata": {"name": ns}} for ns in namespaces]}
        reads = {}
        with TemporaryDirectory() as tmp, patch.object(collect, "KUBECONFIG_DIR", Path(tmp)), redirect_stderr(io.StringIO()):
            meta = cic.collect_cluster_inventory(
                PROJECT, LOCATION, CLUSTER, run=FakeRun(workloads=workloads, governance=governance), reads=reads
            )
        line = cic.seal_record(cic.inventory_record(meta, cic.check_coverage(reads)))
        self.assertLessEqual(len(line[len(cic.RECORD_PREFIX):].encode()), cic.RECORD_MAX_BYTES)
        [entry] = cic.merge_records([(TARGET, line)])["clusters"]
        self.assertEqual(entry["outcome"], "collected")
        return entry

    def test_a_record_of_many_namespaces_keeps_every_high_finding(self):
        """The record carries the findings, not the workload and governance
        rows no merge reads, so on 200 namespaces every high finding reaches
        the manifest and only low ones are cut."""
        count = 200
        entry = self._many_namespaces_entry(count)
        added = [c for c in entry["candidates"] if c["check"] == "added-capabilities"]
        self.assertEqual(len({c["namespace"] for c in added}), count)
        self.assertIn("findings: ", entry["limitations"])

    def test_a_record_too_full_for_its_high_findings_cuts_no_high_before_a_low(self):
        """The reviewer's 600 namespaces: more high findings than 48 KiB holds.
        The cut takes every low one first, then highs from the end, and the
        gap counts them; the rows no merge reads used to leave nine findings."""
        count = 600
        entry = self._many_namespaces_entry(count)
        kept = entry["candidates"]
        self.assertEqual({c["check"] for c in kept}, {"added-capabilities"})
        self.assertGreater(len(kept), count // 3)
        [cut] = [g for g in entry["limitations"].split("; ") if g.startswith("findings: ")]
        _, cut_count, _, total, *_ = cut.split()
        self.assertGreater(int(total), 2 * count)
        self.assertEqual(int(cut_count) + len(kept), int(total))

    def test_a_record_carries_only_what_the_merge_reads(self):
        meta, _ = _collect()
        body = cic.inventory_record(meta)
        self.assertEqual(set(body["inventory"]), cic.RECORD_INVENTORY_KEYS)
        self.assertNotIn("workloads", body["inventory"])
        self.assertNotIn("namespace_governance", body["inventory"])
        self.assertTrue(body["inventory"]["findings"])
        for finding in body["inventory"]["findings"]:
            self.assertNotIn("recommendation", finding)

    def test_record_logs_the_redacted_gaps(self):
        token = "ghp" + "_" + "B" * 36  # built here, so no token shape sits in the source
        meta, _ = _collect()
        meta["gaps"] = [f"cluster description: `gcloud ...` failed (rc=1): {token}"]
        err = io.StringIO()
        with patch.object(cic, "collect_cluster_inventory", lambda *a, **k: json.loads(json.dumps(meta))), \
                patch("sys.stdout", io.StringIO()), redirect_stderr(err):
            rc = cic.main(RECORD_ARGV)
        self.assertEqual(rc, 0)
        self.assertIn("cluster description", err.getvalue())
        self.assertNotIn(token, err.getvalue())


if __name__ == "__main__":
    unittest.main()
