#!/usr/bin/env python3
"""Tests for upgrade_retrospective.py, the upgrade-retrospective collector.

Fixtures under testdata/upgrade_retrospective/ were captured from the dev
fleet on 2026-10-08: `seeded-a` (its control plane and three pools upgraded
2026-10-06..08, with planted shapes) and `gemma-gpu-upgraded` (CronJob pods
in Error, kube-dns Pending), trimmed to the namespaces the tests read.
Signatures the captures do not exhibit (a webhook rejection, an image pull
failure, a volume attach, a NotReady node, a GPU shortage) are built inline
from the same shapes.
"""

import argparse
import copy
import base64
import errno
import hashlib
import inspect
import io
import json
import secrets
import shlex
import shutil
import os
import re
import stat
import zlib
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from contextlib import suppress as contextlib_suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
# Every resolver asks the operator's answer when a run passes neither scope flag: the root-owned
# file the sandbox writes, else KUBEAGENTS_SCOPE_DECLARED. A shell that carries either would turn
# this suite's --project runs into refusals; both are neutralised at import, as the sibling suites do.
os.environ.pop("KUBEAGENTS_SCOPE_DECLARED", None)  # module-level, on purpose
# The sweep width is read from the credential broker (broker_admission); with its
# URLs unset that read makes no request and the width is the fallback, four, so
# no test here reaches the network or depends on the host's broker.
os.environ.pop("CREDENTIAL_PROXY_URL", None)  # module-level, on purpose
os.environ.pop("CREDENTIAL_PROXY_EXEC_URL", None)  # module-level, on purpose
import upgrade_retrospective as ur  # noqa: E402
import report_status  # noqa: E402
import test_collector_run as _shared_run_tests  # noqa: E402
import audit_report  # noqa: E402

# The test-support guards live beside the Platform Agent's shared scripts.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import no_live_google_auth  # noqa: E402

# The longest identifiers a recorded command can carry in its kubeconfig path
# under the shipped platform profile: a 30-character project id, a 40-character
# cluster name, GCP's longest location. A collector's recorded chain is held
# under `audit_report.MAX_COMMAND_CHARS` at this length, since `finish` refuses
# a `checks_run` command over it and the SOPs copy the chain verbatim.
PLATFORM_PROFILE_KUBECONFIG_DIR = Path("/opt/data/profiles/platform/.kubeconfigs")
LONGEST_PROJECT = "p" * 30
LONGEST_CLUSTER = "c" * 40
LONGEST_LOCATION = "northamerica-northeast1-a"

# The collector pages its kinds through `kubectl get --raw`; FakeFleet below
# still answers the one-shot dump by kind, and the adapter feeds the real
# paging from it (test_collector_run.paged_dump_over). The test that asserts
# the paged argv itself patches the real `paged_dump` back in.
_PAGED_DUMP = mock.patch.object(ur, "paged_dump", _shared_run_tests.paged_dump_over())


# `main` opens the gate's Cloud Monitoring session with `default_monitoring_session`, which is
# `google.auth.default()`. The test requirements hold no google-auth (protobuf is their only
# Google package), so in CI that import fails and the run goes on with no session. On a machine
# that has google-auth, the same tests read the developer's credentials and called Cloud
# Monitoring. Every `main` in this module gets the error CI gives; a test that wants a session
# passes one to `collect`.
_NO_MONITORING_SESSION = mock.patch.object(
    ur, "default_monitoring_session", side_effect=ModuleNotFoundError("No module named 'google.auth'", name="google.auth")
)


def setUpModule():
    # No test here loads google.auth: an import that a test leaves unstubbed fails as it does in
    # CI, and fails the module.
    global _NO_GOOGLE_AUTH
    _NO_GOOGLE_AUTH = no_live_google_auth.install()
    _NO_MONITORING_SESSION.start()
    _PAGED_DUMP.start()


def tearDownModule():
    _PAGED_DUMP.stop()
    _NO_MONITORING_SESSION.stop()
    _NO_GOOGLE_AUTH.uninstall()

ur.fleet_scope_args.SCOPE_DECLARED_FILE = "/nonexistent/kube-agents-sandbox/scope-declared"


class TestNoLiveGoogleAuth(unittest.TestCase):
    def test_no_test_in_this_module_can_load_google_auth(self):
        no_live_google_auth.assert_in_force(self, _NO_GOOGLE_AUTH)

    def test_main_gets_no_monitoring_session(self):
        with self.assertRaises(ModuleNotFoundError):
            ur.default_monitoring_session()


FIXTURES = Path(__file__).parent / "testdata" / "upgrade_retrospective"
PROJECT = "example-project"
LOCATION = "us-central1-a"
SEEDED = f"{PROJECT}/{LOCATION}/seeded-a"
GEMMA = f"{PROJECT}/{LOCATION}/gemma-gpu-upgraded"
NOW = datetime(2026, 10, 8, 18, 0, tzinfo=timezone.utc)
SINCE = datetime(2026, 9, 24, 18, 0, tzinfo=timezone.utc)


def load(name):
    with open(FIXTURES / name, encoding="utf-8") as handle:
        return json.load(handle)


def items(name):
    return load(name)["items"]


CLUSTERS = load("clusters.json")
OPERATIONS = load("operations.json")
for _op in OPERATIONS:
    _op["project"] = PROJECT  # `collect` tags each operation with its project; the fixtures are raw gcloud output
READ_FILES = {"pods": "pods", "nodes": "nodes", "events": "events", "pdbs": "pdbs", "owners": "owners", "workloads": "workloads", "storage": "storage", "webhooks": "webhooks", "endpointslices": "endpointslices"}
READS = {
    "seeded-a": {key: items(f"seeded_a_{name}.json") for key, name in READ_FILES.items()},
    "gemma-gpu-upgraded": {key: items(f"gemma_{name}.json") for key, name in READ_FILES.items()},
}
SERVER_CONFIG = load("serverconfig_us-central1-a.json")
API_OFF_STDERR = "ERROR: (gcloud.container.{api}.list) ResponseError: code=403, message=Kubernetes Engine API has not been used in project {project} before or it is disabled. Enable it by visiting https://console.developers.google.com/apis/api/container.googleapis.com/overview?project={project} then retry. reason: SERVICE_DISABLED"
KUBECTL_KINDS = {"pdb": "pdbs", "replicasets,jobs": "owners", "deploy,ds,sts,cronjobs": "workloads", "pv,storageclasses": "storage", "validatingwebhookconfigurations,mutatingwebhookconfigurations": "webhooks"}
INFERENCE = "seeded-capacity/Deployment/inference-server"
PAYMENTS = "seeded-debug/Deployment/payments-api"
TUNER = "kubeagents-system/CronJob/legacy-flowcontrol-tuner"
KUBE_DNS = "kube-system/Deployment/kube-dns"
# The fleet's seeded-fail-closed-gate (bench/tf/fleet/defects-b.tf) as the API serves it: one rule,
# configmaps CREATE in the core group, the API's maximum timeout, namespace and object selectors, and
# a Service that does not exist.
PLANTED_FAIL_CLOSED_GATE = {
    "kind": "ValidatingWebhookConfiguration",
    "metadata": {"name": "seeded-fail-closed-gate", "labels": {"managed-by": "kube-agents-seeded-fleet"}},
    "webhooks": [{
        "name": "gate.seeded.invalid",
        "failurePolicy": "Fail",
        "timeoutSeconds": 30,
        "sideEffects": "None",
        "admissionReviewVersions": ["v1"],
        "matchPolicy": "Equivalent",
        "clientConfig": {"service": {"namespace": "seeded-upgrade", "name": "nonexistent-admission-gate", "path": "/validate", "port": 443}},
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "seeded-upgrade"}},
        "objectSelector": {"matchLabels": {"managed-by": "kube-agents-seeded-fleet"}},
        "rules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["configmaps"], "scope": "Namespaced"}],
    }],
}


def cluster_doc(name):
    doc = copy.deepcopy(next(c for c in CLUSTERS if c["name"] == name))
    doc["project"] = PROJECT
    return doc


def ops_for(name, types=ur.UPGRADE_OPERATION_TYPES):
    return [o for o in OPERATIONS if f"/clusters/{name}" in o["targetLink"] and o["operationType"] in types]


def fleet_scope_env():
    return ur.fleet_scope_args.SCOPE_DECLARED_ENV


ZONE_TIMEOUT_STDERR = "WARNING: The following zones did not respond: us-central1-b. List results may be incomplete."


def owned_by(path, uid):
    """`Path.stat` reporting `uid` as `path`'s owner, the test's own fact rather than the runner's uid,
    real for every other path: the branch a mocked root takes then does not depend on who runs the suite."""
    real = Path.stat

    def fake(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        if self == path:
            return os.stat_result((result.st_mode, result.st_ino, result.st_dev, result.st_nlink, uid, result.st_gid, result.st_size, result.st_atime, result.st_mtime, result.st_ctime))
        return result

    return mock.patch.object(Path, "stat", fake)


def run_of(rc=0, stdout="", stderr=""):
    return ur.Run(["x"], rc, stdout, stderr, 0.01)


LOG_VOLUME_BEFORE = load("log_volume_seeded_a_before.json")["body"]
LOG_VOLUME_AFTER = load("log_volume_seeded_a_after.json")["body"]


class FakeResponse:
    def __init__(self, status_code, text):
        self.status_code, self.text = status_code, text


class FakeSession:
    """Answers the gate's two timeSeries reads per cluster from the recorded
    weeks (the week before the upgrade first, then the week after), with a
    container's after-week scaled by `scale` ({(namespace, container): factor})
    or added by `extra_after` ({(namespace, container): bytes}); `status`,
    `text` and `raises` make the read fail."""

    def __init__(self, scale=None, extra_after=None, status=200, text="", raises=None):
        self.scale, self.extra_after, self.status, self.text, self.raises = dict(scale or {}), dict(extra_after or {}), status, text, raises
        self.calls = []

    def _after(self):
        body = copy.deepcopy(LOG_VOLUME_AFTER)
        for series in body["timeSeries"]:
            labels = series["resource"]["labels"]
            key = (labels.get("namespace_name"), labels.get("container_name"))
            if key in self.scale:
                for point in series["points"]:
                    point["value"]["int64Value"] = str(int(int(point["value"]["int64Value"]) * self.scale[key]))
        for (namespace, container), count in self.extra_after.items():
            body["timeSeries"].append({"resource": {"type": "k8s_container", "labels": {"namespace_name": namespace, "container_name": container, "project_id": PROJECT}}, "metricKind": "DELTA", "valueType": "INT64", "points": [{"value": {"int64Value": str(int(count))}}]})
        return body

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {}), timeout))
        if self.raises:
            raise self.raises
        if self.status != 200:
            return FakeResponse(self.status, self.text)
        body = LOG_VOLUME_BEFORE if len(self.calls) % 2 == 1 else self._after()
        return FakeResponse(200, json.dumps(body))


class FakeFleet:
    """Answers every subprocess the collector issues from the fixtures.
    `broken` names clusters whose get-credentials fails; `kubectl_fail`
    names (cluster, kind) reads that fail."""

    def __init__(self, clusters=None, operations=None, broken=(), kubectl_fail=(), list_rc=0, list_fail=(), ops_fail=(), api_off=(), projects_list_rc=0, projects_listed=None, active_project=PROJECT, api_off_names=None, stall=None, zone_timeout=()):
        self.clusters = clusters if clusters is not None else [cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded")]
        self.operations = operations if operations is not None else OPERATIONS
        self.broken, self.kubectl_fail, self.list_rc, self.list_fail = set(broken), set(kubectl_fail), list_rc, set(list_fail)
        # Projects whose `operations list` fails (a quota error, say).
        self.ops_fail = set(ops_fail)
        # Projects with the Kubernetes Engine API off: both listings refuse with gcloud's words for it,
        # naming the listed project, or `api_off_names` (a quota project with the API off names itself).
        self.api_off = set(api_off)
        self.api_off_names = api_off_names
        # (cluster, read) -> seconds a read hangs before answering; it honours the timeout it is
        # given, as a subprocess does, and answers rc 124 when the hang outlasts it.
        self.stall = stall or {}
        self.timeouts = []
        # Projects whose `clusters list` exits 0 with gcloud's zone-timeout warning on stderr, listing
        # the clusters it reached (the fixture's, less whatever the test left out).
        self.zone_timeout = set(zone_timeout)
        # The fake's clock, for a run handed `clock`: a stall advances it by the time the read took
        # rather than sleeping, so a deadline test decides on this clock and not on a wall-clock second.
        self.now = 0.0
        # An undeclared install's `gcloud projects list`: its exit code, and the projects it names
        # (the active project alone by default; a list without it is a filtered listing).
        self.projects_list_rc, self.projects_listed = projects_list_rc, projects_listed
        # The active gcloud project (`config get-value project`); "" is a configuration with none set.
        self.active_project = active_project
        self.calls = []

    def clock(self):
        return self.now

    def __call__(self, argv, *, timeout=None, env=None):
        self.calls.append(argv)
        joined = " ".join(argv)
        if "clusters list" in joined:
            project = argv[argv.index("--project") + 1]
            if project in self.api_off:
                return run_of(1, "", API_OFF_STDERR.format(project=self.api_off_names or project, api="clusters"))
            if self.list_rc or project in self.list_fail:
                return run_of(self.list_rc or 1, "", "PERMISSION_DENIED")
            return run_of(0, json.dumps([{k: v for k, v in c.items() if k != "project"} for c in self.clusters if c.get("project", PROJECT) == project]), ZONE_TIMEOUT_STDERR if project in self.zone_timeout else "")
        if "operations list" in joined:
            if argv[argv.index("--project") + 1] in self.api_off:
                return run_of(1, "", API_OFF_STDERR.format(project=self.api_off_names or argv[argv.index("--project") + 1], api="operations"))
            if argv[argv.index("--project") + 1] in self.ops_fail:
                return run_of(1, "", "RESOURCE_EXHAUSTED: quota exceeded")
            return run_of(0, json.dumps(self.operations))
        if "get-server-config" in joined:
            return run_of(0, json.dumps(SERVER_CONFIG))
        if "get-credentials" in joined:
            name = argv[4]
            return run_of(1, "", f"ERROR: cluster {name} not found") if name in self.broken else run_of(0)
        if argv[0] == "kubectl":
            kind, kubeconfig = argv[2], (env or {}).get("KUBECONFIG", "")
            cluster = next((c for c in READS if f"_{c}_" in kubeconfig), None)
            key = KUBECTL_KINDS.get(kind, kind)
            if cluster is None or (cluster, key) in self.kubectl_fail:
                return run_of(1, "", "Unable to connect to the server")
            if (cluster, key) in self.stall:
                self.timeouts.append((cluster, key, timeout))
                hang = self.stall[(cluster, key)]
                self.now += min(hang, timeout) if timeout is not None else hang
                if timeout is not None and hang > timeout:
                    return run_of(ur.TIMEOUT_RC, "", "timed out")
            return run_of(0, json.dumps({"items": READS[cluster][key]}))
        if "projects describe" in joined:
            return run_of(0, "123456789\n")
        if "config get-value" in joined:
            return run_of(0, self.active_project + "\n") if self.active_project else run_of(0, "")
        if "projects list" in joined:
            if self.projects_list_rc:
                return run_of(self.projects_list_rc, "", "PERMISSION_DENIED")
            return run_of(0, "\n".join(self.projects_listed if self.projects_listed is not None else [PROJECT]) + "\n")
        raise AssertionError(f"unexpected command {joined}")


def args(**overrides):
    """The scheduled run's arguments: `--full` unless the test narrows the run
    with --cluster or --since, or says otherwise."""
    base = {"project": None, "scope_projects": PROJECT, "scope_unread": None, "scope_exclude_clusters": None, "cluster": None, "since": None, "ledger": None, "guards": None, "output": None, "report": None, "no_report": False, "dry_run": False, "reset_ledger": False, "probe_lock": False, "export_state": False, "latest_report": False, "manifest_file": None, "after_upgrade": False}
    base.update(overrides)
    base.setdefault("full", base["cluster"] is None and base["since"] is None and bool(base["scope_projects"]))
    if "full" in overrides:
        base["full"] = overrides["full"]
    return mock.Mock(**base)


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.clusters = [cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded")]
        self.ledger_same = {"version": 1, "clusters": {
            SEEDED: {**ur.versions_of(self.clusters[0]), "last_run": "2026-10-08T10:00:00Z"},
            GEMMA: {**ur.versions_of(self.clusters[1]), "last_run": "2026-10-08T10:00:00Z"},
        }}

    def test_new_cluster_is_first_seen_with_the_whole_window(self):
        selected, unchanged, _ = ur.select_clusters(self.clusters, ur.empty_ledger(), OPERATIONS, since=SINCE, forced=set())
        self.assertEqual({s.key for s in selected}, {SEEDED, GEMMA})
        self.assertEqual(unchanged, [])
        seeded = next(s for s in selected if s.key == SEEDED)
        self.assertEqual(seeded.status, "new")
        self.assertEqual(seeded.reasons, ["first seen"])
        self.assertEqual(seeded.window_start, SINCE)
        self.assertEqual([ur.operation_summary(o)["type"] for o in seeded.operations], ["UPGRADE_MASTER", "UPGRADE_NODES", "UPGRADE_NODES", "UPGRADE_NODES"])

    def test_upgraded_by_version(self):
        ledger = copy.deepcopy(self.ledger_same)
        ledger["clusters"][SEEDED]["control_plane"] = "1.34.12-gke.1011000"
        ledger["clusters"][SEEDED]["node_pools"]["default-pool"] = "1.34.12-gke.1011000"
        selected, unchanged, _ = ur.select_clusters(self.clusters, ledger, [], since=SINCE, forced=set())
        self.assertEqual([s.key for s in selected], [SEEDED])
        self.assertEqual(selected[0].status, "upgraded")
        self.assertIn("control plane 1.34.12-gke.1011000 -> 1.35.8-gke.1380001", selected[0].reasons)
        self.assertIn("node pool default-pool 1.34.12-gke.1011000 -> 1.35.8-gke.1380001", selected[0].reasons)
        self.assertEqual([u["cluster"] for u in unchanged], [GEMMA])

    def test_upgraded_by_operation_since_last_run(self):
        ledger = copy.deepcopy(self.ledger_same)
        ledger["clusters"][SEEDED]["last_run"] = "2026-10-08T03:00:00Z"
        selected, _, _ = ur.select_clusters(self.clusters, ledger, OPERATIONS, since=SINCE, forced=set())
        self.assertEqual([s.key for s in selected], [SEEDED])
        self.assertEqual(selected[0].reasons, ["2 upgrade operation(s) since 2026-10-08T03:00:00Z"])
        self.assertEqual([ur.operation_summary(o)["target"] for o in selected[0].operations], ["idle-batch-pool", "pinned-inference-pool"])

    def test_unchanged_cluster_is_listed_not_reviewed(self):
        selected, unchanged, _ = ur.select_clusters(self.clusters, self.ledger_same, OPERATIONS, since=SINCE, forced=set())
        self.assertEqual(selected, [])
        self.assertEqual([(u["cluster"], u["last_run"]) for u in unchanged], [(GEMMA, "2026-10-08T10:00:00Z"), (SEEDED, "2026-10-08T10:00:00Z")])

    def test_forced_cluster_is_reviewed_even_if_unchanged(self):
        selected, unchanged, _ = ur.select_clusters(self.clusters, self.ledger_same, OPERATIONS, since=SINCE, forced={GEMMA})
        self.assertEqual([s.key for s in selected], [GEMMA])
        self.assertEqual(selected[0].status, "forced")
        self.assertEqual(selected[0].reasons, ["forced by --cluster"])
        self.assertEqual(selected[0].window_start, SINCE)
        self.assertEqual([u["cluster"] for u in unchanged], [SEEDED])

    def test_operations_are_keyed_by_project(self):
        other = [c for c in self.clusters if c["name"] == "seeded-a"][0]
        twin = copy.deepcopy(other)
        twin["project"] = "other-project"
        ops = copy.deepcopy(OPERATIONS)
        for op in ops:
            op["project"] = PROJECT
        selected, _, _ = ur.select_clusters([other, twin], ur.empty_ledger(), ops, since=SINCE, forced=set())
        by_key = {s.key: s for s in selected}
        self.assertEqual(len(by_key[SEEDED].operations), 4)
        self.assertEqual(by_key[f"other-project/{LOCATION}/seeded-a"].operations, [])

    def test_new_pool_is_not_an_upgrade(self):
        ledger = copy.deepcopy(self.ledger_same)
        del ledger["clusters"][SEEDED]["node_pools"]["idle-batch-pool"]
        selected, unchanged, _ = ur.select_clusters(self.clusters, ledger, [], since=SINCE, forced=set())
        self.assertEqual(selected, [])
        self.assertEqual(len(unchanged), 2)

    def test_partial_read_reselects_the_cluster(self):
        ledger = copy.deepcopy(self.ledger_same)
        ledger["clusters"][SEEDED]["partial_read"] = "2026-10-08T12:00:00Z"
        selected, _, _ = ur.select_clusters(self.clusters, ledger, [], since=SINCE, forced=set())
        self.assertEqual([(s.key, s.reasons) for s in selected], [(SEEDED, ["previous review at 2026-10-08T12:00:00Z read the cluster partially"])])

    def test_ledger_entry_never_reviewed_is_still_new(self):
        ledger = copy.deepcopy(self.ledger_same)
        ledger["clusters"][GEMMA]["last_run"] = None
        selected, _, _ = ur.select_clusters(self.clusters, ledger, [], since=SINCE, forced=set())
        self.assertEqual([(s.key, s.status) for s in selected], [(GEMMA, "new")])


class OperationsTest(unittest.TestCase):
    def test_target_link_names_pool_or_control_plane(self):
        self.assertEqual(ur.parse_target_link("https://container.googleapis.com/v1/projects/1/zones/us-central1-a/clusters/seeded-a/nodePools/default-pool"), ("us-central1-a", "seeded-a", "default-pool"))
        self.assertEqual(ur.parse_target_link("https://container.googleapis.com/v1/projects/1/locations/us-central1/clusters/host"), ("us-central1", "host", None))
        self.assertIsNone(ur.parse_target_link("nonsense"))

    def test_summary_carries_duration_and_error_text(self):
        op = copy.deepcopy(ops_for("seeded-a")[-1])
        errored = next(o for o in OPERATIONS if o.get("error"))
        op["error"], op["statusMessage"] = errored["error"], errored["statusMessage"]
        summary = ur.operation_summary(op)
        self.assertEqual(summary["type"], "UPGRADE_NODES")
        self.assertEqual(summary["target"], "pinned-inference-pool")
        self.assertEqual(summary["duration_s"], 3814)
        self.assertIn("does not have enough resources", summary["error"])
        self.assertIsNone(ur.operation_summary(ops_for("seeded-a")[0])["error"])

    def test_a_retry_with_a_status_message_and_no_error_is_not_a_clean_retry(self):
        # One predicate decides a failed operation everywhere: `operation_summary` reads the failure as
        # `error.message` or `statusMessage`, so a later operation that reached DONE with a
        # `statusMessage` and no `error` object is a failed operation to the guard and the Error, and
        # does not clear the earlier guard as a clean retry; without the message it does.
        bad = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/idle-batch-pool" in o["targetLink"]))
        errored = next(o for o in OPERATIONS if o.get("error"))
        bad["error"], bad["statusMessage"] = errored["error"], errored["statusMessage"]
        [guard] = ur.operation_guards_for(SEEDED, [ur.operation_summary(bad)], "2026-10-08T18:00:00Z")
        retry = {**copy.deepcopy(bad), "name": "operation-retry", "startTime": "2026-10-20T03:00:00Z", "endTime": "2026-10-20T03:12:00Z"}
        retry.pop("error", None)
        self.assertTrue(ur._operation_failed(ur.operation_summary(retry)))
        later = "2026-10-22T18:00:00Z"
        result = ur.recheck_operation_guards([guard], [bad, retry], {PROJECT}, set(), later)
        self.assertEqual((result["refreshed"], result["cleared"]), ([guard["id"]], []))
        retry.pop("statusMessage", None)
        result = ur.recheck_operation_guards([guard], [bad, retry], {PROJECT}, set(), later)
        self.assertEqual(([item["id"] for item in result["cleared"]], result["refreshed"]), ([guard["id"]], []))

    def test_list_operations_filters_type_and_window_itself(self):
        fleet = FakeFleet()
        ops, error = ur.list_operations(PROJECT, datetime(2026, 10, 7, tzinfo=timezone.utc), run=fleet)
        self.assertIsNone(error)
        # The filter keeps the fixture's upgrade operations; an `all` over an emptied list would hold.
        self.assertTrue(ops)
        self.assertTrue(all(o["operationType"] in ur.UPGRADE_OPERATION_TYPES for o in ops))
        # Bounded by end, never by start: an operation that ended inside the window counts whatever
        # its start, and one still in flight has no end to bound.
        self.assertTrue(all(o.get("endTime") is None or ur.parse_ts(o["endTime"]) >= datetime(2026, 10, 7, tzinfo=timezone.utc) for o in ops))
        self.assertIn("--filter", fleet.calls[0])
        self.assertIn("UPGRADE_MASTER OR UPGRADE_NODES", " ".join(fleet.calls[0]))
        self.assertIn("endTime>=2026-10-07T00:00:00Z OR status!=DONE", " ".join(fleet.calls[0]))

    def test_list_operations_records_a_failed_read(self):
        ops, error = ur.list_operations(PROJECT, SINCE, run=lambda argv, **kw: run_of(1, "", "denied"))
        self.assertEqual(ops, [])
        self.assertIn("rc=1", error)

    def test_paged_json_words_a_failed_page_with_its_rc_or_the_readers_reason(self):
        """A page that exited non-zero is worded as `run_json` words it, the command being
        the page that failed rather than the read's kind list; one that exited 0 and
        still failed quotes the paged reader's own text for what was wrong with it."""
        cr = ur.collector_run
        events_page = "kubectl get --raw '/api/v1/events?limit=500&fieldSelector=type%3DWarning'"
        items, error = ur.paged_json("events", {"fieldSelector": "type=Warning"}, run=lambda argv, **kw: run_of(1, "", "denied"), timeout=5, env=None)
        self.assertEqual((items, error), (None, f"{events_page} rc=1: denied"))
        for stdout, reason in (("{not json", cr.PAGE_NOT_JSON_TEXT), ("", cr.PAGE_EMPTY_TEXT), ('{"kind": "Status"}', cr.PAGE_NOT_A_LIST_TEXT)):
            with self.subTest(stdout=stdout):
                items, error = ur.paged_json("events", {"fieldSelector": "type=Warning"}, run=lambda argv, **kw: run_of(0, stdout, ""), timeout=5, env=None)
                self.assertEqual((items, error), (None, f"{events_page} failed: {reason}"))

    def test_paged_json_names_the_page_that_failed_not_the_kind_list(self):
        """The real paging: when the jobs page of the two-kind `owners` read fails, the
        error names that page (`replicasets,jobs` says nothing about which kind failed,
        and a failed read's command is recorded nowhere else); when a pods continue
        page fails, the error names that page with its token elided."""

        def jobs_denied(argv, **kw):
            if argv[3].startswith("/apis/batch/v1/jobs?"):
                return ur.Run(argv, 1, "", "denied", 0.01)
            return ur.Run(argv, 0, json.dumps({"metadata": {}, "items": []}), "", 0.01)

        def second_pods_page_cut(argv, **kw):
            if "continue=" in argv[3]:
                return ur.Run(argv, 74, '{"items": [{"metadata": {"na', "credential proxy output truncated at 8388608 bytes (kept 8388608 bytes of stdout; exit 74)", 0.01)
            return ur.Run(argv, 0, json.dumps({"metadata": {"continue": "eyJ2IjoibWV0YS5rOHMuaW8vdjEiLCJydiI6MTIzNDU2Nzg5LCJzdGFydCI6ImRlZmF1bHQvd2ViLTdkOWY4YjZjNWQtcTJ4N3pcdTAwMDAifQ"}, "items": [{"metadata": {"name": "a"}}]}), "", 0.01)

        with mock.patch.object(ur, "paged_dump", _shared_run_tests.cr.paged_dump):
            items, error = ur.paged_json("replicasets,jobs", None, run=jobs_denied, timeout=5, env=None)
            self.assertEqual((items, error), (None, "kubectl get --raw '/apis/batch/v1/jobs?limit=500' rc=1: denied"))
            items, error = ur.paged_json("pods", None, run=second_pods_page_cut, timeout=5, env=None)
        self.assertIsNone(items)
        self.assertTrue(error.startswith("kubectl get --raw '/api/v1/pods?limit=500&continue=…' rc=74: credential proxy output truncated"), error)
        self.assertNotIn("eyJ2", error)


def symptoms_of(name, reads=None, ops=None, window=SINCE):
    cluster = cluster_doc(name)
    return ur.collect_symptoms(cluster, reads if reads is not None else READS[name], ops if ops is not None else ops_for(name), window)


def rename_pod(pods, old, new):
    """The same failing pod under a new name, as a controller's replacement would be."""
    out = []
    for p in pods:
        if p["metadata"]["name"] == old:
            p = copy.deepcopy(p)
            p["metadata"]["name"] = new
        out.append(p)
    return out


def by_object(symptoms, obj, category=None):
    return [s for s in symptoms if s["object"] == obj and (category is None or s["category"] == category)]


def entries(symptom):
    return {(c["entry"], c["confidence"]) for c in symptom["classifications"]}


def pod(name, namespace="apps", phase="Running", containers=1, node="gke-seeded-a-default-pool-62ac8ee0-d595", statuses=None, scheduled_message=None, owner=None, images=None, node_selector=None, args_=None):
    doc = {
        "metadata": {"name": name, "namespace": namespace, "labels": {"app": name}, "ownerReferences": [{"kind": owner, "name": f"{name}-owner"}] if owner else []},
        "spec": {"nodeName": node, "containers": [{"name": f"c{i}", "image": (images or ["busybox:1.36"] * containers)[i], "args": args_ or []} for i in range(containers)], "nodeSelector": node_selector or {}},
        "status": {"phase": phase, "conditions": [], "containerStatuses": statuses or []},
    }
    if scheduled_message is not None:
        doc["status"]["phase"] = "Pending"
        doc["spec"]["nodeName"] = None
        doc["status"]["conditions"] = [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": scheduled_message}]
    elif phase == "Running" and not statuses:
        doc["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
    return doc


def event(reason, message, kind="Pod", name="x", namespace="apps", last="2026-10-08T12:00:00Z"):
    return {"type": "Warning", "reason": reason, "message": message, "involvedObject": {"kind": kind, "name": name, "namespace": namespace}, "lastTimestamp": last, "firstTimestamp": last, "count": 1, "metadata": {"creationTimestamp": last}}


def waiting(reason, message="", container="c0"):
    return {"name": container, "state": {"waiting": {"reason": reason, "message": message}}}


def oom(container="c0"):
    return {"name": container, "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}}


class ClassifierFixtureTest(unittest.TestCase):
    """One captured symptom per signature the captures carry."""
    def setUp(self):
        self.seeded = symptoms_of("seeded-a")
        self.gemma = symptoms_of("gemma-gpu-upgraded")

    def test_entry_2_capacity_from_kube_dns_without_gpu_entry(self):
        rows = by_object(self.gemma, KUBE_DNS, "pending")
        self.assertEqual(len(rows), 1)
        # No node-pool operation in gemma's window: capacity is medium.
        self.assertEqual(entries(rows[0]), {(2, ur.MEDIUM)})
        self.assertTrue(rows[0]["system"])
        self.assertEqual(rows[0]["classifications"][0]["evidence"], "2 of 3 pods: Insufficient cpu; e.g. kube-dns-797f658fb6-cjtqz")
        self.assertIn(ur.GATE_CLOSED_TEXT, rows[0]["classifications"][0]["detail"])

    def test_pool_gated_entries_are_high_only_after_a_pool_operation(self):
        reads = {**READS["seeded-a"]}
        rows = by_object(symptoms_of("seeded-a", reads=reads, ops=[]), INFERENCE, "pending")
        self.assertEqual(entries(rows[0]), {(2, ur.MEDIUM)})
        rows = by_object(symptoms_of("seeded-a"), INFERENCE, "pending")
        self.assertEqual(entries(rows[0]), {(2, ur.HIGH)})

    def test_displaced_pinned_replica_is_entry_2_and_a_pure_selector_miss_is_12(self):
        # The fixture's displaced pinned replica (inference-server, pinned to pinned-inference-pool by
        # `seeded-role`): the scheduler writes "Insufficient cpu" for the pool the pod targets and a
        # "didn't match" clause for every pool it does not, so the row is entry 2 and never 12.
        # seeded-b's pinned-batch-runner has the same shape; the captures carry seeded-a.
        rows = by_object(self.seeded, INFERENCE, "pending")
        self.assertEqual(len(rows), 1)
        self.assertEqual(entries(rows[0]), {(2, ur.HIGH)})
        [two] = rows[0]["classifications"]
        self.assertEqual(two["evidence"], "3 of 4 pods: Insufficient cpu; e.g. inference-server-778b78fdb8-cp2pf")
        self.assertEqual(rows[0]["pods"], ["inference-server-778b78fdb8-cp2pf", "inference-server-778b78fdb8-ld26r", "inference-server-778b78fdb8-zxlkz"])
        nodes = READS["seeded-a"]["nodes"]
        displaced = "0/4 nodes are available: 1 Insufficient cpu, 3 node(s) didn't match Pod's node affinity/selector. preemption: 0/4 nodes are available: 1 No preemption victims found for incoming pod, 3 Preemption is not helpful for scheduling."
        runner = pod("pinned-batch-runner-6d5f8b7c9-x2k4q", namespace="seeded-upgrade", scheduled_message=displaced, node_selector={"cloud.google.com/gke-nodepool": "pinned-inference-pool"})
        [row] = symptoms_of("seeded-a", reads={"pods": [runner], "nodes": nodes, "events": [], "pdbs": []})
        self.assertEqual(entries(row), {(2, ur.HIGH)})
        self.assertEqual(row["classifications"][0]["evidence"], "1 of 1 pods: Insufficient cpu; e.g. pinned-batch-runner-6d5f8b7c9-x2k4q")
        # A label no seeded-a node carries (`seeded-role` is `pinned-inference` on the one node that has
        # it): the nodes read says no node can take the pod, entry 12 at medium, the clause set quoted.
        self.assertNotIn("batch", {n["metadata"]["labels"].get("seeded-role") for n in nodes})
        pure = pod("pinned-batch-runner-6d5f8b7c9-x2k4q", namespace="seeded-upgrade", scheduled_message="0/4 nodes are available: 4 node(s) didn't match Pod's node affinity/selector. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling.", node_selector={"seeded-role": "batch"})
        [row] = symptoms_of("seeded-a", reads={"pods": [pure], "nodes": nodes, "events": [], "pdbs": []})
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], f"{ur.NO_NODE_CARRIES_FORMAT.format(labels='seeded-role=batch')}; {ur.LABEL_NOT_DROPPED_TEXT}")
        self.assertEqual(row["classifications"][0]["evidence_core"], "0/4 nodes are available: 4 node(s) didn't match Pod's node affinity/selector")
        # The order is one table the classifier iterates, most specific first, 12 last.
        self.assertEqual(ur.ENTRY_ORDER, (7, 6, 19, 18, 14, 15, 20, 17, 3, 2, 1, 5, 12))
        self.assertEqual(set(ur.ENTRY_MATCHERS), set(ur.ENTRY_ORDER))

    def test_entry_14_oomkilled_single_container_on_cgroup_v2(self):
        rows = by_object(self.seeded, PAYMENTS, "not-ready")
        self.assertEqual(rows[0]["reason"], "CrashLoopBackOff")
        self.assertEqual(entries(rows[0]), {(14, ur.MEDIUM)})
        self.assertEqual(rows[0]["classifications"][0]["detail"], "14 or 15 on cgroup v2; 1 container(s)")
        self.assertIn("1 of 1 pods: container api OOMKilled exit 137", rows[0]["classifications"][0]["evidence"])
        self.assertIn("EFFECTIVE_CGROUP_MODE_V2", rows[0]["classifications"][0]["evidence"])

    def test_entry_1_budget_held_a_drain_past_an_hour_per_node(self):
        rows = by_object(self.seeded, "seeded-capacity/PodDisruptionBudget/inference-server", "pdb")
        self.assertEqual(len(rows), 1)
        self.assertEqual(entries(rows[0]), {(1, ur.HIGH)})
        self.assertIn("pinned-inference-pool", rows[0]["classifications"][0]["evidence"])
        self.assertIn("63 min over 1 node(s)", rows[0]["classifications"][0]["evidence"])

    def test_budget_hold_is_filed_when_every_covered_pod_was_displaced(self):
        # Take away the one replica that landed on the surge node: the three Pending replicas carry no
        # nodeName, but two were created inside the pinned-inference-pool drain, so the hold is still filed.
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        landed = next(p for p in pods if p["metadata"]["name"] == "inference-server-778b78fdb8-txlv7")
        landed["spec"]["nodeName"] = None
        landed["status"] = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/4 nodes are available: 1 Insufficient cpu.", "lastTransitionTime": "2026-10-08T05:30:00Z"}]}
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods}) if s["category"] == "pdb"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["upgraded_pools"], ["pinned-inference-pool"])
        self.assertEqual(entries(rows[0]), {(1, ur.HIGH)})
        # A pool named on the pod's own selector or its owner's template counts too.
        for p in pods:
            if p["metadata"]["name"].startswith("inference-server"):
                p["metadata"]["creationTimestamp"] = "2026-09-25T17:02:48Z"
                p["spec"]["nodeSelector"] = {"cloud.google.com/gke-nodepool": "pinned-inference-pool"}
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods}) if s["category"] == "pdb"]
        self.assertEqual(len(rows), 1)
        for p in pods:
            if p["metadata"]["name"].startswith("inference-server"):
                p["spec"]["nodeSelector"] = {}
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        next(w for w in workloads if w["metadata"]["name"] == "inference-server")["spec"]["template"]["spec"]["nodeSelector"] = {"cloud.google.com/gke-nodepool": "pinned-inference-pool"}
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods, "workloads": workloads}) if s["category"] == "pdb"]
        self.assertEqual(len(rows), 1)
        # The fixture's own template selector is a custom label (`seeded-role: pinned-inference`): it
        # resolves to the pool through the pools' labels, the same way the Pending-pod gate reads it.
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods}) if s["category"] == "pdb"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["upgraded_pools"], ["pinned-inference-pool"])
        # With no placement, no selector on pod or template and no drain-time creation, nothing links the budget.
        bare = copy.deepcopy(workloads)
        next(w for w in bare if w["metadata"]["name"] == "inference-server")["spec"]["template"]["spec"].pop("nodeSelector")
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods, "workloads": bare}) if s["category"] == "pdb"]
        self.assertEqual(rows, [])

    def test_budget_on_a_pool_nothing_drained_is_not_a_failure(self):
        self.assertEqual(by_object(self.gemma, "kubeagents-system/PodDisruptionBudget/gemma-server"), [])
        ops_without_pool = [o for o in ops_for("seeded-a") if "pinned-inference-pool" not in o["targetLink"]]
        self.assertEqual(by_object(symptoms_of("seeded-a", ops=ops_without_pool), "seeded-capacity/PodDisruptionBudget/inference-server"), [])

    def test_entry_6_job_pods_in_error_collapse_onto_their_cronjob(self):
        [row] = by_object(self.gemma, TUNER)
        self.assertEqual(row["reason"], "Error")
        self.assertEqual(row["owner_kind"], "CronJob")
        self.assertEqual(entries(row), {(6, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["evidence"], "2 of 2 pods: CronJob pod in Error; name mentions flowcontrol; e.g. legacy-flowcontrol-tuner-29857980-9r4jr")

    def test_unclassified_symptom_writes_a_guard_with_its_source(self):
        # inventory-api's CreateContainerConfigError matches no row: a Warning with a failure guard,
        # `unclassified` in the entry slot, sourced from pod state (the re-check that clears it is in
        # test_recheck_clears_a_guard_whose_finding_is_gone).
        [row] = by_object(symptoms_of("seeded-a"), "seeded-stall/Deployment/inventory-api")
        [guard] = ur.guards_for(SEEDED, [row], "2026-10-08T18:00:00Z")
        self.assertEqual((guard["id"], guard["entry"], guard["title"], guard["source"], guard["check"], guard["reviews"]), (f"{SEEDED}#failure#unclassified#seeded-stall/Deployment/inventory-api", None, ur.UNCLASSIFIED, "not-ready", ur.CHECK_SYMPTOM_UNCLASSIFIED, 1))
        # An event-only unclassified symptom (a ConfigMap mount failure) is held as not re-checkable.
        mount = event("FailedMount", 'MountVolume.SetUp failed for volume "config" : object "apps"/"settings" not registered', name="web-7d9f8b6c5-abcde")
        [row] = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "events": READS["seeded-a"]["events"] + [mount]}) if s["object"] == "apps/Pod/web-7d9f8b6c5-abcde"]
        [guard] = ur.guards_for(SEEDED, [row], "2026-10-08T18:00:00Z")
        self.assertEqual((guard["entry"], guard["source"], guard["check"]), (None, ur.GUARD_SOURCE_EVENT, ur.CHECK_SYMPTOM_UNCLASSIFIED))

    def test_unclassified_symptom_is_still_reported(self):
        rows = by_object(self.seeded, "seeded-stall/Deployment/inventory-api", "not-ready")
        self.assertEqual(rows[0]["reason"], "CreateContainerConfigError")
        self.assertEqual(entries(rows[0]), {(None, ur.MEDIUM)})
        self.assertEqual(rows[0]["classifications"][0]["title"], ur.UNCLASSIFIED)

    def test_healthy_pods_are_not_symptoms(self):
        pods = {p for s in self.seeded for p in s.get("pods") or []}
        self.assertNotIn("cgroup-blind-jvm-79dd4fb5c-dxxjg", pods)
        self.assertNotIn("legacy-registry-pull-7979df9ddc-flfzz", pods)
        self.assertIn("inference-server-778b78fdb8-cp2pf", pods)

    def test_user_namespaces_come_before_system(self):
        flags = [s["system"] for s in self.gemma]
        self.assertEqual(flags, sorted(flags))

    def test_pods_whose_activity_predates_the_window_are_dropped(self):
        old = pod("old-job-abcde", phase="Failed", owner="Job", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": "2026-08-01T00:00:00Z"}}}])
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [old]}
        names = {s["name"] for s in symptoms_of("seeded-a", reads=reads)}
        self.assertNotIn("old-job-abcde-owner", names)
        self.assertNotIn("old-job-abcde", names)
        old["status"]["containerStatuses"][0]["state"]["terminated"]["finishedAt"] = "2026-10-08T01:00:00Z"
        names = {s["name"] for s in symptoms_of("seeded-a", reads=reads)}
        self.assertIn("old-job-abcde-owner", names)

    def test_events_outside_the_window_are_dropped(self):
        # The capture's own events all collapse into pod rows or fall outside EVENT_REASONS, so a kept
        # event is planted: an attach failure last seen 2026-10-08T12:00Z.
        attach = event("FailedAttachVolume", "AttachVolume.Attach failed for volume pv-1", name="inference-server-778b78fdb8-zzzzz", namespace="seeded-capacity")
        reads = {**READS["seeded-a"], "events": READS["seeded-a"]["events"] + [attach]}
        kept = [s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == "event"]
        self.assertEqual([(s["object"], s["reason"]) for s in kept], [(INFERENCE, "FailedAttachVolume")])
        late = [s for s in symptoms_of("seeded-a", reads=reads, window=datetime(2026, 10, 9, tzinfo=timezone.utc)) if s["category"] == "event"]
        self.assertEqual(late, [])


class ClassifierSignatureTest(unittest.TestCase):
    """Signatures built from the captured shapes."""
    def classify(self, pods=(), nodes=None, events=(), pdbs=(), ops=None, name="seeded-a", owners=(), workloads=()):
        reads = {"pods": list(pods), "nodes": nodes if nodes is not None else READS["seeded-a"]["nodes"], "events": list(events), "pdbs": list(pdbs), "owners": list(owners), "workloads": list(workloads)}
        return symptoms_of(name, reads=reads, ops=ops)

    def test_entry_7_webhook_rejection(self):
        rejection = event("FailedCreate", 'Error creating: Internal error occurred: failed calling webhook "gate.example.io": Post "https://gate.apps.svc:443/validate": no endpoints available', kind="ReplicaSet")
        # Event text alone: a namespace user can write an Event, so the match is medium, marked, and
        # the excerpt is quoted as the object's own text.
        [row] = self.classify(events=[rejection])
        self.assertEqual(entries(row), {(7, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], "webhook gate.example.io; " + ur.FROM_EVENT_TEXT_DETAIL.format(source=ur.TEXT_SOURCE_EVENT))
        self.assertEqual(row["classifications"][0]["evidence"], f'{ur.TEXT_SOURCE_EVENT} reads "FailedCreate {rejection["message"]}"')
        # The ReplicaSet's own ReplicaFailure condition, set by its controller, agrees: high.
        failing = {"kind": "ReplicaSet", "metadata": {"name": "x", "namespace": "apps"}, "status": {"conditions": [{"type": "ReplicaFailure", "status": "True", "reason": "FailedCreate"}]}}
        [row] = self.classify(events=[rejection], owners=[failing])
        self.assertEqual(entries(row), {(7, ur.HIGH)})
        self.assertEqual(row["classifications"][0]["detail"], "webhook gate.example.io; from event text; ReplicaSet condition ReplicaFailure=True agrees")
        self.assertTrue(row["classifications"][0]["evidence"].startswith(f'{ur.TEXT_SOURCE_EVENT} reads "'))
        # The quoted excerpt travels as the object's own text into the guard.
        [guard] = ur.guards_for(SEEDED, [row], "2026-10-08T18:00:00Z")
        self.assertTrue(guard["evidence"].startswith(f'{ur.TEXT_SOURCE_EVENT} reads "'))

    def test_termination_message_alone_is_medium_unless_the_container_state_agrees(self):
        # The driver text sits in the container's termination message, which the workload writes. The
        # container's current state, terminated with a non-zero exit, is the kubelet's and agrees: high.
        crashed = pod("cuda-job", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "message": "CUDA Error 803: system has unsupported display driver / cuda driver combination"}}}])
        [row] = self.classify(pods=[crashed])
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        self.assertEqual(row["classifications"][0]["detail"], "from container termination message; container c0 state Error agrees")
        self.assertIn(f'{ur.TEXT_SOURCE_TERMINATION} reads "Error 803"', row["classifications"][0]["evidence"])
        # The same text in a previous termination while the container now runs: nothing the API server
        # set agrees that the driver fails now, so medium and marked.
        running = pod("cuda-job", statuses=[{"name": "c0", "state": {"running": {}}, "lastState": {"terminated": {"reason": "Error", "exitCode": 1, "message": "CUDA Error 803", "finishedAt": "2026-10-08T12:00:00Z"}}}])
        [row] = self.classify(pods=[running])
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], ur.FROM_EVENT_TEXT_DETAIL.format(source=ur.TEXT_SOURCE_TERMINATION))

    def test_entry_12_holds_only_when_no_node_carries_the_pinned_label(self):
        # The discriminator is the nodes read, not the scheduler's message. Every fixture node carries
        # `beta.kubernetes.io/arch=amd64`; one carries `seeded-role=pinned-inference`; none carries `team`.
        nodes = READS["seeded-a"]["nodes"]
        carried = {(k, v) for n in nodes for k, v in n["metadata"]["labels"].items()}
        self.assertIn(("beta.kubernetes.io/arch", "amd64"), carried)
        self.assertIn(("seeded-role", "pinned-inference"), carried)
        self.assertNotIn("team", {k for k, _ in carried})
        miss = "0/4 nodes are available: 4 node(s) didn't match Pod's node affinity/selector. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling."
        # Misses alone with a label no node carries: row 12, medium (a label the pool never carried, a
        # deleted pool or a pool at zero nodes read the same), the clause set quoted as evidence.
        [row] = self.classify(pods=[pod("legacy", scheduled_message=miss, node_selector={"team": "legacy"})])
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], f"no node carries team=legacy; {ur.LABEL_NOT_DROPPED_TEXT}")
        self.assertEqual(row["classifications"][0]["evidence_core"], "0/4 nodes are available: 4 node(s) didn't match Pod's node affinity/selector")
        # The same message with a label every node carries: the pod's own pool evaluated it and refused
        # it for a reason the message does not keep; unclassified, never 12.
        [row] = self.classify(pods=[pod("arch-pinned", scheduled_message=miss, node_selector={"beta.kubernetes.io/arch": "amd64"})])
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})
        # A pin a node carries beside the clause naming the pool's refusal: rows 2 and 18 were tried
        # first; a taint, a pod-count ceiling or a cordon is neither, so unclassified.
        pinned = {"seeded-role": "pinned-inference"}
        for own in ("1 node(s) had untolerated taint {dedicated: batch}", "1 Too many pods", "1 node(s) were unschedulable"):
            with self.subTest(own=own):
                message = f"0/4 nodes are available: {own}, 3 node(s) didn't match Pod's node affinity/selector. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling."
                [row] = self.classify(pods=[pod("batch", scheduled_message=message, node_selector=pinned)])
                self.assertEqual(entries(row), {(None, ur.MEDIUM)})
        # The same clauses with a label no node carries: row 12 holds and the detail names the pool's
        # own reason; a dotted taint key does not end the clause set, which runs to the preemption
        # sentence.
        spot = "0/5 nodes are available: 2 node(s) had untolerated taint {cloud.google.com/gke-spot: true}, 3 node(s) didn't match Pod's node affinity/selector. preemption: 0/5 nodes are available: 5 Preemption is not helpful for scheduling."
        [row] = self.classify(pods=[pod("legacy", scheduled_message=spot, node_selector={"team": "legacy"})])
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], f"no node carries team=legacy; {ur.LABEL_NOT_DROPPED_TEXT}; " + ur.OWN_POOL_REASON_FORMAT.format(clauses="2 node(s) had untolerated taint {cloud.google.com/gke-spot: true}"))
        self.assertEqual(row["classifications"][0]["evidence_core"], "0/5 nodes are available: 2 node(s) had untolerated taint {cloud.google.com/gke-spot: true}, 3 node(s) didn't match Pod's node affinity/selector")
        # A GPU clause files as row 18, which precedes 12.
        gpu = "0/3 nodes are available: 1 Insufficient nvidia.com/gpu, 2 node(s) didn't match Pod's node affinity/selector. preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling."
        [row] = self.classify(pods=[pod("trainer", scheduled_message=gpu, node_selector={"team": "legacy"})])
        self.assertEqual({c["entry"] for c in row["classifications"]}, {18})
        # The repository's entry-12 reproduction (bench/upgrade-scenarios/evidence/12/label.txt) once
        # the pool is rebuilt: the replacement node does not carry `team=legacy`, the message is misses
        # alone, and the preemption sentence's own `0/3 nodes are available` is not part of the set.
        rebuilt = "0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector. no new claims to deallocate, preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling."
        [row] = self.classify(pods=[pod("label-pinned-5746f57c68-ghnpj", scheduled_message=rebuilt, node_selector={"team": "legacy"})])
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["evidence_core"], "0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector")
        # Its drain-time message on a settled cluster whose node still carries the label (a cordon by
        # hand): the cordon refused the pod, unclassified.
        drain = "0/3 nodes are available: 1 node(s) were unschedulable, 2 node(s) didn't match Pod's node affinity/selector. no new claims to deallocate, preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling."
        [row] = self.classify(pods=[pod("label-pinned-5746f57c68-ghnpj", scheduled_message=drain, node_selector=pinned)])
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})
        # No nodes read: nothing can say, unclassified. A nodes read that lists no node: row 12.
        legacy = pod("legacy", scheduled_message=miss, node_selector={"team": "legacy"})
        [row] = symptoms_of("seeded-a", reads={"pods": [legacy], "events": [], "pdbs": []})
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})
        [row] = self.classify(pods=[legacy], nodes=[])
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        # A FailedScheduling event row takes its pins from its owner's template, as the pool gate
        # does; with none it is unclassified, never 12.
        workloads = copy.deepcopy([w for w in READS["seeded-a"]["workloads"] if w["metadata"]["name"] == "payments-api"])
        workloads[0]["spec"]["template"]["spec"]["nodeSelector"] = {"team": "legacy"}
        gone = event("FailedScheduling", miss, name="payments-api-79b77b8c67-gone1", namespace="seeded-debug")
        [row] = by_object(self.classify(events=[gone], owners=READS["seeded-a"]["owners"], workloads=workloads), PAYMENTS)
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        self.assertTrue(row["classifications"][0]["detail"].startswith(f"no node carries team=legacy; {ur.LABEL_NOT_DROPPED_TEXT}"), row["classifications"][0]["detail"])
        [row] = by_object(self.classify(events=[gone], owners=READS["seeded-a"]["owners"]), PAYMENTS)
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})

    def test_rows_2_and_18_read_a_clause_set_with_a_dotted_key_whole(self):
        # The clause set runs to the scheduler's trailing sentence (`SCHEDULING_TAIL_RE`), so a period
        # inside a reason, `nvidia.com/gpu` or a `{node.kubernetes.io/not-ready: }` taint key, is part
        # of it, and rows 2 and 18 read their clauses from the whole set.
        self.assertEqual(ur.SCHEDULING_TAIL_RE.pattern, r"\. (?:no new claims to deallocate, )?preemption:")
        pinned = {"seeded-role": "pinned-inference"}
        gpu = "0/3 nodes are available: 1 Insufficient nvidia.com/gpu, 2 node(s) didn't match Pod's node affinity/selector. no new claims to deallocate, preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling."
        [row] = self.classify(pods=[pod("trainer", scheduled_message=gpu, node_selector=pinned)])
        self.assertEqual({c["entry"] for c in row["classifications"]}, {18})
        self.assertEqual(row["classifications"][0]["evidence_core"], "Insufficient nvidia.com/gpu")
        self.assertEqual(ur.SCHEDULING_TAIL_RE.split(gpu, 1)[0], "0/3 nodes are available: 1 Insufficient nvidia.com/gpu, 2 node(s) didn't match Pod's node affinity/selector")
        taint = "0/2 nodes are available: 1 node(s) had untolerated taint {node.kubernetes.io/not-ready: }, 1 Insufficient cpu. preemption: 0/2 nodes are available: 2 Preemption is not helpful for scheduling."
        [row] = self.classify(pods=[pod("api", scheduled_message=taint, node_selector=pinned)])
        self.assertEqual({c["entry"] for c in row["classifications"]}, {2})
        self.assertEqual(row["classifications"][0]["evidence_core"], "Insufficient cpu")
        self.assertEqual(ur.SCHEDULING_TAIL_RE.split(taint, 1)[0], "0/2 nodes are available: 1 node(s) had untolerated taint {node.kubernetes.io/not-ready: }, 1 Insufficient cpu")

    def test_the_pool_gate_opens_only_on_a_pool_the_pod_could_land_on(self):
        # A Pending pod with no pin is not placeable on every pool: a taint it does not tolerate and an
        # extended resource it requests are hard constraints, so only an upgrade of a pool it could
        # land on opens its gate. pinned-inference-pool's node is tainted and offers a GPU here.
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        gpu_node = next(n for n in nodes if n["metadata"]["labels"]["cloud.google.com/gke-nodepool"] == "pinned-inference-pool")
        gpu_node.setdefault("spec", {})["taints"] = [{"key": "dedicated", "value": "inference", "effect": "NoSchedule"}]
        gpu_node.setdefault("status", {}).setdefault("allocatable", {})["nvidia.com/gpu"] = "1"
        ops = ops_for("seeded-a")
        gpu_pool_only = [o for o in ops if "/nodePools/pinned-inference-pool" in o["targetLink"]]
        cpu_pool_only = [o for o in ops if "/nodePools/default-pool" in o["targetLink"]]
        cpu_pod = pod("web", scheduled_message="0/4 nodes are available: 3 Insufficient cpu, 1 node(s) had untolerated taint {dedicated: inference}. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling.")
        [row] = self.classify(pods=[cpu_pod], nodes=nodes, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(2, ur.MEDIUM)})
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        [row] = self.classify(pods=[cpu_pod], nodes=nodes, ops=cpu_pool_only)
        self.assertEqual(entries(row), {(2, ur.HIGH)})
        gpu_pod = pod("trainer", scheduled_message="0/4 nodes are available: 1 Insufficient nvidia.com/gpu, 3 Insufficient nvidia.com/gpu. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling.")
        gpu_pod["spec"]["tolerations"] = [{"key": "dedicated", "operator": "Equal", "value": "inference", "effect": "NoSchedule"}]
        gpu_pod["spec"]["containers"][0]["resources"] = {"requests": {"nvidia.com/gpu": "1"}, "limits": {"nvidia.com/gpu": "1"}}
        [row] = self.classify(pods=[gpu_pod], nodes=nodes, ops=cpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        [row] = self.classify(pods=[gpu_pod], nodes=nodes, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        # Entry 18's own mechanism takes the resource out of allocatable on the nodes the upgrade rebuilt
        # (the device plugin never registers). A taint the pod merely tolerates by name says nothing of
        # what the pool offered, so `dedicated=inference` alone leaves the gate closed under either
        # pool's operation; what opens it is the pool's own evidence -- GKE's `nvidia.com/gpu=present`
        # taint, the accelerator label on its nodes, or its accelerator config in the cluster record --
        # and only for the upgraded pool, so the CPU pool's operation never opens a GPU pod's gate.
        def pool_of(node):
            return node["metadata"]["labels"]["cloud.google.com/gke-nodepool"]

        def reads_of(node_list):
            return {"pods": [gpu_pod], "nodes": node_list, "events": [], "pdbs": [], "owners": [], "workloads": []}

        stripped = copy.deepcopy(nodes)
        del next(n for n in stripped if pool_of(n) == "pinned-inference-pool")["status"]["allocatable"]["nvidia.com/gpu"]
        for ops in (gpu_pool_only, cpu_pool_only):
            [row] = self.classify(pods=[gpu_pod], nodes=stripped, ops=ops)
            self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        gke_gpu = copy.deepcopy(stripped)
        next(n for n in gke_gpu if pool_of(n) == "pinned-inference-pool")["spec"]["taints"] = [{"key": "nvidia.com/gpu", "value": "present", "effect": "NoSchedule"}]
        gke_pod = copy.deepcopy(gpu_pod)
        gke_pod["spec"]["tolerations"] = [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}]
        [row] = self.classify(pods=[gke_pod], nodes=gke_gpu, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        [row] = self.classify(pods=[gke_pod], nodes=gke_gpu, ops=cpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        labelled = copy.deepcopy(stripped)
        next(n for n in labelled if pool_of(n) == "pinned-inference-pool")["metadata"]["labels"]["cloud.google.com/gke-accelerator"] = "nvidia-l4"
        [row] = self.classify(pods=[gpu_pod], nodes=labelled, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        [row] = self.classify(pods=[gpu_pod], nodes=labelled, ops=cpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        recorded = cluster_doc("seeded-a")
        next(p for p in recorded["nodePools"] if p["name"] == "pinned-inference-pool")["config"].update(accelerators=[{"acceleratorType": "nvidia-l4", "acceleratorCount": "1"}], taints=[{"key": "dedicated", "value": "inference", "effect": "NO_SCHEDULE"}])
        [row] = ur.collect_symptoms(recorded, reads_of(stripped), gpu_pool_only, SINCE)
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        [row] = ur.collect_symptoms(recorded, reads_of(stripped), cpu_pool_only, SINCE)
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        # A GPU pod that also tolerates a spot CPU pool's taint by name: the spot pool offered no GPU, so
        # its upgrade alone opens nothing, and the GPU pool's still does.
        spot = copy.deepcopy(nodes)
        for n in spot:
            if pool_of(n) == "default-pool":
                n.setdefault("spec", {})["taints"] = [{"key": "cloud.google.com/gke-spot", "value": "true", "effect": "NoSchedule"}]
        spot_pod = copy.deepcopy(gpu_pod)
        spot_pod["spec"]["tolerations"].append({"key": "cloud.google.com/gke-spot", "operator": "Equal", "value": "true", "effect": "NoSchedule"})
        [row] = self.classify(pods=[spot_pod], nodes=spot, ops=cpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        [row] = self.classify(pods=[spot_pod], nodes=spot, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        # A pool with no node left counts as a failed surge, not an idle pool: its operation says it had
        # nodes to upgrade (NODES_TOTAL), the record carries what the pod requests, and the pod tolerates
        # the record's taints; a CPU pod the record's taint refuses, or an operation that upgraded no
        # node, opens nothing.
        gone = [n for n in nodes if pool_of(n) != "pinned-inference-pool"]
        [row] = self.classify(pods=[gpu_pod], nodes=gone, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        [row] = ur.collect_symptoms(recorded, reads_of(gone), gpu_pool_only, SINCE)
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        [row] = ur.collect_symptoms(recorded, {**reads_of(gone), "pods": [cpu_pod]}, gpu_pool_only, SINCE)
        self.assertEqual(entries(row), {(2, ur.MEDIUM)})
        [row] = self.classify(pods=[cpu_pod], nodes=gone, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(2, ur.HIGH)})
        idle = copy.deepcopy(gpu_pool_only)
        for metric in (m for op in idle for m in op["progress"]["metrics"] if m["name"] == ur.OPERATION_METRIC_NODES_TOTAL):
            metric["intValue"] = "0"
        [row] = ur.collect_symptoms(recorded, reads_of(gone), idle, SINCE)
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        [row] = self.classify(pods=[cpu_pod], nodes=gone, ops=idle)
        self.assertEqual(entries(row), {(2, ur.MEDIUM)})
        # Without a nodes read nothing narrows the fallback: any upgraded pool opens the gate, as before.
        [row] = symptoms_of("seeded-a", reads={"pods": [cpu_pod], "events": [], "pdbs": []}, ops=gpu_pool_only)
        self.assertEqual(entries(row), {(2, ur.HIGH)})

    def test_row_12_reads_every_node_selector_requirement_operator(self):
        # The node test is the API's own predicate: the nodeSelector and any one required term, every
        # expression by its operator. A pod kept off spot nodes by `DoesNotExist` or `NotIn [true]` and
        # refused by its standard pool for `Insufficient cpu` is row 2, the standard node satisfying the
        # term by absence; `Exists` on a key no node carries is row 12; `Gt` and `Lt` compare integers;
        # `matchFields` reads the node's name.
        mixed = "0/3 nodes are available: 1 Insufficient cpu, 2 node(s) didn't match Pod's node affinity/selector. preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling."
        misses = "0/4 nodes are available: 4 node(s) didn't match Pod's node affinity/selector. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling."
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        nodes[0]["metadata"]["labels"]["tier-rank"] = "3"
        hostname = nodes[0]["metadata"]["name"]

        def with_terms(message, *expressions, fields=()):
            p = pod("api", scheduled_message=message)
            term = {"matchExpressions": list(expressions)}
            if fields:
                term["matchFields"] = list(fields)
            p["spec"]["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}}}
            return p

        cases = (
            ("DoesNotExist", with_terms(mixed, {"key": "cloud.google.com/gke-spot", "operator": "DoesNotExist"}), {(2, ur.HIGH)}),
            ("NotIn", with_terms(mixed, {"key": "cloud.google.com/gke-preemptible", "operator": "NotIn", "values": ["true"]}), {(2, ur.HIGH)}),
            ("Exists absent", with_terms(misses, {"key": "team", "operator": "Exists"}), {(12, ur.MEDIUM)}),
            ("Gt satisfied", with_terms(mixed, {"key": "tier-rank", "operator": "Gt", "values": ["2"]}), {(2, ur.HIGH)}),
            ("Gt unsatisfied", with_terms(misses, {"key": "tier-rank", "operator": "Gt", "values": ["5"]}), {(12, ur.MEDIUM)}),
            ("Lt satisfied", with_terms(mixed, {"key": "tier-rank", "operator": "Lt", "values": ["4"]}), {(2, ur.HIGH)}),
            ("matchFields", with_terms(mixed, fields=({"key": "metadata.name", "operator": "In", "values": [hostname]},)), {(2, ur.HIGH)}),
            ("matchFields miss", with_terms(misses, fields=({"key": "metadata.name", "operator": "In", "values": ["gone-node"]},)), {(12, ur.MEDIUM)}),
        )
        for label, p, expected in cases:
            with self.subTest(label):
                [row] = self.classify(pods=[p], nodes=nodes)
                self.assertEqual(entries(row), expected)
        [row] = self.classify(pods=[with_terms(misses, {"key": "team", "operator": "Exists"})], nodes=nodes)
        self.assertEqual(row["classifications"][0]["detail"], f"no node carries team Exists; {ur.LABEL_NOT_DROPPED_TEXT}")

    def test_entry_12_is_high_only_with_a_sourced_dropped_label_entry(self):
        # The shipped table is empty: no GKE release note or document names a label removal, and
        # kubeadm's `node-role.kubernetes.io/master` is a label no GKE node carried. The high branch is
        # reached only with an entry injected here.
        self.assertEqual(ur.DROPPED_NODE_LABELS, {})
        miss = "0/4 nodes are available: 4 node(s) didn't match Pod's node affinity/selector. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling."
        master = {"node-role.kubernetes.io/master": ""}
        [row] = self.classify(pods=[pod("on-master", scheduled_message=miss, node_selector=master)])
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], f"no node carries node-role.kubernetes.io/master=; {ur.LABEL_NOT_DROPPED_TEXT}")
        with mock.patch.dict(ur.DROPPED_NODE_LABELS, {"node-role.kubernetes.io/master": (1, 24)}):
            [row] = self.classify(pods=[pod("on-master", scheduled_message=miss, node_selector=master)])
            self.assertEqual(entries(row), {(12, ur.HIGH)})
            self.assertEqual(row["classifications"][0]["detail"], "no node carries node-role.kubernetes.io/master=; node-role.kubernetes.io/master dropped in 1.24")
            # The clause set decides no row: the pool's own reason beside the misses is named, the
            # grade stands.
            mixed = "0/4 nodes are available: 1 node(s) were unschedulable, 3 node(s) didn't match Pod's node affinity/selector. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling."
            [row] = self.classify(pods=[pod("on-master", scheduled_message=mixed, node_selector=master)])
            self.assertEqual(entries(row), {(12, ur.HIGH)})
            self.assertEqual(row["classifications"][0]["detail"], "no node carries node-role.kubernetes.io/master=; node-role.kubernetes.io/master dropped in 1.24; " + ur.OWN_POOL_REASON_FORMAT.format(clauses="1 node(s) were unschedulable"))
            # On a cluster below that minor the label is not yet dropped.
            old = cluster_doc("seeded-a")
            old["currentMasterVersion"] = "1.23.17-gke.1700"
            for p in old["nodePools"]:
                p["version"] = "1.23.17-gke.1700"
            reads = {"pods": [pod("on-master", scheduled_message=miss, node_selector=master)], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}
            [row] = ur.collect_symptoms(old, reads, ops_for("seeded-a"), SINCE)
            self.assertEqual(entries(row), {(12, ur.MEDIUM)})
            self.assertEqual(row["classifications"][0]["detail"], f"no node carries node-role.kubernetes.io/master=; {ur.LABEL_NOT_DROPPED_TEXT}")

    def test_entry_19_volume_affinity_is_not_entry_12(self):
        [row] = self.classify(pods=[pod("pd-reader", scheduled_message="0/4 nodes are available: 1 node(s) had volume node affinity conflict, 3 node(s) didn't match PersistentVolume's node affinity.")])
        self.assertEqual(entries(row), {(19, ur.HIGH)})

    def test_entry_19_attach_and_mount_events(self):
        rows = self.classify(events=[event("FailedAttachVolume", "AttachVolume.Attach failed for volume pv-1"), event("FailedMount", "MountVolume.WaitForAttach failed for volume pvc-0b7c: timed out waiting for the condition", name="y")])
        self.assertEqual([entries(r) for r in rows], [{(19, ur.MEDIUM)}, {(19, ur.MEDIUM)}])
        self.assertEqual(rows[0]["classifications"][0]["evidence"], f'{ur.TEXT_SOURCE_EVENT} reads "FailedAttachVolume AttachVolume.Attach failed for volume pv-1"')
        self.assertEqual(rows[0]["classifications"][0]["detail"], ur.FROM_EVENT_TEXT_DETAIL.format(source=ur.TEXT_SOURCE_EVENT))
        # The pod the event names sitting Pending is the API server agreeing with the event text; the
        # row's own grade is medium either way, and the detail names what agreed.
        stuck = pod("y", phase="Pending", statuses=[waiting("ContainerCreating")])
        stuck["status"]["startTime"] = "2026-10-08T10:00:00Z"
        [row] = [s for s in self.classify(events=[event("FailedMount", "MountVolume.WaitForAttach failed for volume pvc-0b7c: timed out waiting for the condition", name="y")], pods=[stuck]) if s["category"] == "event"]
        self.assertEqual(entries(row), {(19, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], "from event text; pod y phase Pending agrees")

    def test_configmap_mount_failure_is_not_entry_19(self):
        [row] = self.classify(events=[event("FailedMount", 'MountVolume.SetUp failed for volume "config" : object "gke-gmp-system"/"collector" not registered')])
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})
        # The kubelet's generic mount-timeout sentence names ConfigMaps too.
        [row] = self.classify(events=[event("FailedMount", "Unable to attach or mount volumes: unmounted volumes=[config], unattached volumes=[config kube-api-access-x]: timed out waiting for the condition")])
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})

    def test_kernel_oomkilling_event_is_charged_to_the_pod_on_that_node(self):
        seeded = symptoms_of("seeded-a")
        self.assertEqual([s for s in seeded if s["reason"] == ur.OOM_NODE_EVENT_REASON], [])
        without_payments = {**READS["seeded-a"], "pods": [p for p in READS["seeded-a"]["pods"] if "payments-api" not in p["metadata"]["name"]]}
        rows = [s for s in symptoms_of("seeded-a", reads=without_payments) if s["reason"] == ur.OOM_NODE_EVENT_REASON]
        self.assertEqual([r["object"] for r in rows], ["Node/gke-seeded-a-default-pool-62ac8ee0-d595"])

    def test_pod_events_implied_by_the_pod_row_are_collapsed(self):
        seeded = symptoms_of("seeded-a")
        self.assertEqual([s for s in seeded if s["category"] == "event" and s["reason"] in ur.EVENT_REASONS_IMPLIED_BY_POD], [])
        self.assertEqual(len(by_object(seeded, INFERENCE)), 1)

    def test_entry_20_image_pull_names_the_host(self):
        failing = pod("legacy-pull", statuses=[waiting("ImagePullBackOff", 'Back-off pulling image "k8s.gcr.io/pause:3.9"')], images=["k8s.gcr.io/pause:3.9"])
        ops = [o for o in ops_for("seeded-a") if "idle-batch-pool" not in o["targetLink"]]
        # Alone: medium, nothing shows the image still pulls on an untouched node.
        [row] = self.classify(pods=[failing], ops=ops)
        self.assertEqual(entries(row), {(20, ur.MEDIUM)})
        self.assertIn("no pod with this image running on an untouched pool", row["classifications"][0]["detail"])
        # The same image Running on the untouched idle-batch-pool: the mechanism, high.
        twin = pod("legacy-pull-old", images=["k8s.gcr.io/pause:3.9"], node="gke-seeded-a-idle-batch-pool-a5fd3288-q4ts")
        twin["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
        [row] = self.classify(pods=[failing, twin], ops=ops)
        self.assertEqual(entries(row), {(20, ur.HIGH)})
        self.assertIn("image host k8s.gcr.io; same image running on an untouched pool", row["classifications"][0]["detail"])
        [row] = self.classify(pods=[pod("hub-pull", statuses=[waiting("ErrImagePull")])])
        self.assertIn(f"image host {ur.DEFAULT_IMAGE_HOST}", row["classifications"][0]["detail"])

    def test_reason_hit_on_a_sidecar_quotes_the_sidecar(self):
        # The main container crash-loops, the sidecar cannot pull: entry 20 on the sidecar's reason,
        # evidenced by the sidecar's own text, not the headline container's.
        statuses = [
            {"name": "main", "state": {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off 5m0s restarting failed container=main"}}, "restartCount": 7},
            {"name": "sidecar", "state": {"waiting": {"reason": "ImagePullBackOff", "message": 'Back-off pulling image "k8s.gcr.io/pause:3.9"'}}},
        ]
        [row] = self.classify(pods=[pod("api", containers=2, statuses=statuses, images=["example.com/api:1", "k8s.gcr.io/pause:3.9"])])
        self.assertEqual({c["entry"] for c in row["classifications"]}, {20})
        self.assertIn('ImagePullBackOff Back-off pulling image "k8s.gcr.io/pause:3.9"', row["classifications"][0]["evidence"])
        self.assertNotIn("CrashLoopBackOff", row["classifications"][0]["evidence"])

    def test_entry_18_gpu_shortage_and_driver_error(self):
        [row] = self.classify(pods=[pod("cuda-job", scheduled_message="0/2 nodes are available: 2 Insufficient nvidia.com/gpu.")])
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        [row] = self.classify(pods=[pod("cuda-job", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "message": "CUDA Error 803: system has unsupported display driver / cuda driver combination"}}}])])
        self.assertEqual(entries(row), {(18, ur.HIGH)})
        # Without a pool operation the driver error is medium like the other pool-gated entries.
        [row] = self.classify(pods=[pod("cuda-job", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "message": "CUDA Error 803"}}}])], ops=[])
        self.assertEqual(entries(row), {(18, ur.MEDIUM)})
        # An image name containing `nvidia` in a pull back-off is entry 20, not 18.
        [row] = self.classify(pods=[pod("torch", statuses=[waiting("ImagePullBackOff", 'Back-off pulling image "nvcr.io/nvidia/pytorch:24.01"')], images=["nvcr.io/nvidia/pytorch:24.01"])])
        self.assertEqual({c["entry"] for c in row["classifications"]}, {20})

    def test_multi_container_oom_is_14_or_15_only_on_cgroup_v2(self):
        [row] = self.classify(pods=[pod("workers", containers=2, statuses=[oom("c0"), {"name": "c1", "state": {"running": {}}}])])
        self.assertEqual(entries(row), {(14, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], "14 or 15 on cgroup v2; 2 container(s)")
        cluster = cluster_doc("seeded-a")
        for p in cluster["nodePools"]:
            p["config"]["effectiveCgroupMode"] = ur.CGROUP_V1_MODE
        reads = {"pods": [pod("workers", containers=2, statuses=[oom("c0"), {"name": "c1", "state": {"running": {}}}])], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}
        [row] = ur.collect_symptoms(cluster, reads, ops_for("seeded-a"), SINCE)
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})
        self.assertIn("neither 14 or 15", row["classifications"][0]["detail"])

    def test_oom_with_unknown_cgroup_mode_is_14_or_15(self):
        [row] = self.classify(pods=[pod("mystery", node="not-a-known-node", statuses=[oom()])])
        self.assertEqual(entries(row), {(14, ur.MEDIUM)})
        self.assertIn("14 or 15", row["classifications"][0]["detail"])

    def test_entry_17_node_not_ready_after_pool_upgrade(self):
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        broken = next(n for n in nodes if n["metadata"]["labels"]["cloud.google.com/gke-nodepool"] == "idle-batch-pool")
        for cond in broken["status"]["conditions"]:
            if cond["type"] == "Ready":
                cond["status"], cond["message"] = "False", "container runtime network not ready"
        [row] = self.classify(nodes=nodes)
        self.assertEqual(row["category"], "node")
        self.assertEqual(entries(row), {(17, ur.HIGH)})
        self.assertIn("after UPGRADE_NODES on idle-batch-pool", row["classifications"][0]["evidence"])
        [row] = self.classify(nodes=nodes, ops=[])
        self.assertEqual(entries(row), {(17, ur.MEDIUM)})

    def test_entry_17_network_unavailable(self):
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"][:1])
        nodes[0]["status"]["conditions"].append({"type": "NetworkUnavailable", "status": "True", "reason": "NoRouteCreated"})
        [row] = self.classify(nodes=nodes)
        self.assertEqual(row["reason"], "NetworkUnavailable=True")
        self.assertEqual({c["entry"] for c in row["classifications"]}, {17})

    def test_entry_2_insufficient_memory(self):
        [row] = self.classify(pods=[pod("big", scheduled_message="0/4 nodes are available: 4 Insufficient memory.")])
        self.assertEqual(entries(row), {(2, ur.HIGH)})

    def test_event_only_scheduling_failure_needs_pool_evidence(self):
        gpu_pool_only = [o for o in ops_for("seeded-a") if "pinned-inference-pool" in o["targetLink"]]
        # The dead pods' events resolve to a Deployment whose template pins default-pool: untouched, medium.
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        payments = next(w for w in workloads if w["metadata"]["name"] == "payments-api")
        payments["spec"]["template"]["spec"]["nodeSelector"] = {"cloud.google.com/gke-nodepool": "default-pool"}
        pods = [p for p in READS["seeded-a"]["pods"] if "payments-api" not in p["metadata"]["name"]]
        events = [event("FailedScheduling", "0/4 nodes are available: 4 Insufficient cpu.", name="payments-api-79b77b8c67-gone1", namespace="seeded-debug")]
        reads = {**READS["seeded-a"], "pods": pods, "workloads": workloads, "events": events}
        [row] = by_object(symptoms_of("seeded-a", reads=reads, ops=gpu_pool_only), PAYMENTS)
        self.assertEqual(entries(row), {(2, ur.MEDIUM)})
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        # Pinned to the touched pool the gate opens, but the pods are gone and the event is the only
        # text: medium, marked as event text alone.
        payments["spec"]["template"]["spec"]["nodeSelector"] = {"cloud.google.com/gke-nodepool": "pinned-inference-pool"}
        [row] = by_object(symptoms_of("seeded-a", reads=reads, ops=gpu_pool_only), PAYMENTS)
        self.assertEqual(entries(row), {(2, ur.MEDIUM)})
        self.assertNotIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        self.assertIn(ur.FROM_EVENT_TEXT_DETAIL.format(source=ur.TEXT_SOURCE_EVENT), row["classifications"][0]["detail"])
        self.assertEqual(row["classifications"][0]["evidence_core"], f'{ur.TEXT_SOURCE_EVENT} reads "Insufficient cpu"')
        # No pool evidence at all on an event row: closed.
        payments["spec"]["template"]["spec"].pop("nodeSelector")
        [row] = by_object(symptoms_of("seeded-a", reads=reads, ops=gpu_pool_only), PAYMENTS)
        self.assertEqual(entries(row), {(2, ur.MEDIUM)})
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])

    def test_pending_pod_pinned_to_an_untouched_pool_is_medium(self):
        # Friday's rollout touched gpu-pool only; a pod pinned to default-pool that cannot schedule is not its doing.
        gpu_pool_only = copy.deepcopy([o for o in ops_for("seeded-a") if "pinned-inference-pool" in o["targetLink"]])
        pinned = pod("web", scheduled_message="0/4 nodes are available: 4 Insufficient cpu.", node_selector={"cloud.google.com/gke-nodepool": "default-pool"})
        [row] = self.classify(pods=[pinned], ops=gpu_pool_only)
        self.assertEqual(entries(row), {(2, ur.MEDIUM)})
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        pinned["spec"]["nodeSelector"] = {"cloud.google.com/gke-nodepool": "pinned-inference-pool"}
        [row] = self.classify(pods=[pinned], ops=gpu_pool_only)
        self.assertEqual(entries(row), {(2, ur.HIGH)})
        free = pod("web", scheduled_message="0/4 nodes are available: 4 Insufficient cpu.")
        [row] = self.classify(pods=[free], ops=gpu_pool_only)
        self.assertEqual(entries(row), {(2, ur.HIGH)})

    def test_entry_6_no_matches_for_kind(self):
        rejection = event("FailedCreate", 'error: unable to recognize "manifest.yaml": no matches for kind "FlowSchema" in version "flowcontrol.apiserver.k8s.io/v1beta3"', kind="CronJob")
        [row] = self.classify(events=[rejection])
        self.assertEqual(entries(row), {(6, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], ur.FROM_EVENT_TEXT_DETAIL.format(source=ur.TEXT_SOURCE_EVENT))
        # The CronJob's Job carries a Failed condition its controller set: the API server agrees.
        job = {"kind": "Job", "metadata": {"name": "x-29300000", "namespace": "apps", "ownerReferences": [{"kind": "CronJob", "name": "x"}]}, "status": {"conditions": [{"type": "Failed", "status": "True"}]}}
        [row] = self.classify(events=[rejection], owners=[job])
        self.assertEqual(entries(row), {(6, ur.HIGH)})
        self.assertEqual(row["classifications"][0]["detail"], "from event text; Job condition Failed=True agrees")

    def test_entry_6_needs_a_job_owner_and_an_error(self):
        [row] = self.classify(pods=[pod("legacy-flowcontrol-caller", phase="Failed", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1}}}])])
        self.assertEqual(entries(row), {(None, ur.MEDIUM)})

    def test_env_values_never_reach_the_symptom_row(self):
        secret_pod = pod("legacy-flowcontrol-sync-abcde", phase="Failed", owner="Job", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": "2026-10-08T12:00:00Z"}}}])
        secret_pod["spec"]["containers"][0]["env"] = [{"name": "DB_PASSWORD", "value": "hunter2-not-for-the-report"}, {"name": "API", "value": "flowcontrol.apiserver.k8s.io/v1beta3"}]
        [row] = self.classify(pods=[secret_pod])
        self.assertEqual(entries(row), {(6, ur.MEDIUM)})
        self.assertEqual(row["api_markers"], ["flowcontrol", "v1beta"])
        self.assertIn("name and spec mentions flowcontrol, v1beta", row["classifications"][0]["evidence"])
        self.assertNotIn("hunter2", json.dumps(row))
        self.assertNotIn("spec_text", row)

    def test_series_event_is_dated_by_its_last_observation(self):
        stale_first = {"type": "Warning", "reason": "FailedScheduling", "message": "0/2 nodes are available: 1 Insufficient cpu.", "involvedObject": {"kind": "Pod", "name": "x", "namespace": "apps"}, "eventTime": "2026-09-01T00:00:00Z", "series": {"count": 596, "lastObservedTime": "2026-10-08T12:00:00Z"}, "metadata": {"creationTimestamp": "2026-09-01T00:00:00Z"}}
        [row] = self.classify(events=[stale_first])
        self.assertEqual((row["count"], row["last_seen"]), (596, "2026-10-08T12:00:00Z"))
        kept = symptoms_of("seeded-a", reads={**READS["seeded-a"], "events": [stale_first]}, window=datetime(2026, 10, 7, tzinfo=timezone.utc))
        self.assertIn("apps/Pod/x", {s["object"] for s in kept if s["category"] == "event"})

    def test_long_running_pod_that_lost_readiness_in_the_window_is_kept(self):
        old = pod("api")
        old["status"]["startTime"] = "2026-08-01T00:00:00Z"
        old["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T05:00:00Z"}]
        [row] = self.classify(pods=[old])
        self.assertEqual((row["category"], row["reason"]), ("not-ready", "NotReady"))
        old["status"]["conditions"][0]["lastTransitionTime"] = "2026-08-02T00:00:00Z"
        self.assertEqual(self.classify(pods=[old]), [])

    def test_completed_init_container_is_not_a_failure_reason(self):
        p = pod("web")
        p["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T05:00:00Z"}]
        p["status"]["initContainerStatuses"] = [{"name": "init", "state": {"terminated": {"reason": "Completed", "exitCode": 0, "finishedAt": "2026-10-08T04:00:00Z"}}}]
        [row] = self.classify(pods=[p])
        self.assertEqual((row["reason"], row["containers"]), ("NotReady", []))

    def test_budget_selector_with_match_expressions(self):
        labels = {"app": "inference-server", "tier": "web"}
        self.assertTrue(ur._selector_matches({"matchExpressions": [{"key": "app", "operator": "In", "values": ["inference-server"]}]}, labels))
        self.assertFalse(ur._selector_matches({"matchExpressions": [{"key": "tier", "operator": "NotIn", "values": ["web"]}]}, labels))
        self.assertTrue(ur._selector_matches({"matchLabels": {"app": "inference-server"}, "matchExpressions": [{"key": "tier", "operator": "Exists"}]}, labels))
        self.assertFalse(ur._selector_matches({"matchLabels": {"app": "inference-server"}, "matchExpressions": [{"key": "tier", "operator": "DoesNotExist"}]}, labels))
        # policy/v1: an empty selector matches every pod in the namespace.
        self.assertTrue(ur._selector_matches({}, labels))
        pdbs = copy.deepcopy(READS["seeded-a"]["pdbs"])
        pdbs[0]["spec"]["selector"] = {"matchExpressions": [{"key": "app", "operator": "In", "values": ["inference-server"]}]}
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pdbs": pdbs}) if s["category"] == "pdb"]
        self.assertEqual(entries(rows[0]), {(1, ur.HIGH)})

    def test_empty_budget_selector_covers_the_namespace_and_an_absent_one_covers_nothing(self):
        # A namespace-wide "evict nothing" budget: `selector: {}` covers every pod in seeded-capacity,
        # so the drained pool's replicas link it to the hold; a budget with no selector covers none.
        pdbs = copy.deepcopy(READS["seeded-a"]["pdbs"])
        pdbs[0]["spec"]["selector"] = {}
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pdbs": pdbs}) if s["category"] == "pdb"]
        self.assertEqual([(r["upgraded_pools"], r["message"].split(" pods=")[1].split(" ")[0]) for r in rows], [(["pinned-inference-pool"], str(len([p for p in READS["seeded-a"]["pods"] if p["metadata"]["namespace"] == "seeded-capacity"])))])
        pdbs[0]["spec"].pop("selector")
        self.assertEqual([s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pdbs": pdbs}) if s["category"] == "pdb"], [])
        # The risk shape reads the same two spellings: an empty selector covers the workloads, an
        # absent one none, so a spec that forbids disruption counts its replicas only with the former.
        pdbs[0]["spec"]["selector"], pdbs[0]["spec"]["maxUnavailable"] = {}, 0
        [shape] = [s for s in ur.budget_shapes(pdbs, READS["seeded-a"]["workloads"]) if s["object"].endswith("PodDisruptionBudget/inference-server")]
        self.assertEqual(shape["confidence"], ur.HIGH)
        self.assertIn(" over ", shape["evidence"])
        pdbs[0]["spec"].pop("selector")
        [shape] = [s for s in ur.budget_shapes(pdbs, READS["seeded-a"]["workloads"]) if s["object"].endswith("PodDisruptionBudget/inference-server")]
        self.assertNotIn(" over ", shape["evidence"])

    def test_entry_1_is_high_on_a_drained_pool_held_or_not(self):
        def metric(op, name, value):
            for m in op["progress"]["metrics"]:
                if m["name"] == name:
                    m["intValue"] = str(value)

        ops = copy.deepcopy(ops_for("seeded-a"))
        quick = next(o for o in ops if "pinned-inference-pool" in o["targetLink"])
        quick["endTime"] = "2026-10-08T04:30:00Z"
        metric(quick, ur.OPERATION_METRIC_PDB_DELAY, 0)
        rows = [s for s in symptoms_of("seeded-a", ops=ops) if s["category"] == "pdb"]
        self.assertEqual(entries(rows[0]), {(1, ur.HIGH)})
        self.assertNotIn("drain held", rows[0]["classifications"][0]["detail"])
        # The captured operation carries GKE's own measure of the hold: read, and named as measured.
        # The budget's spec (maxUnavailable 1) allows disruption; it sits at zero because three of its
        # four replicas are Pending, so the detail and the mitigation point at the pods' own incident.
        downstream = 'budget inference-server: spec {"maxUnavailable": 1} allows disruption; at zero because 3 of 4 covered pod(s) are not ready, the covered pods\' own incident'
        held = [s for s in symptoms_of("seeded-a") if s["category"] == "pdb"]
        self.assertEqual(held[0]["classifications"][0]["detail"], f"{downstream}; drain held by the budget on pinned-inference-pool (NODE_PDB_DELAY_SECONDS 3598 s, measured by GKE)")
        self.assertIn("took 63 min over 1 node(s); NODE_PDB_DELAY_SECONDS 3598 s", held[0]["classifications"][0]["evidence"])
        self.assertEqual((held[0]["budget_downstream"], held[0]["spec_forbids"], held[0]["not_ready"], held[0]["expected_pods"]), (True, False, 3, 4))
        lines = ur.mitigation_lines(held[0], held[0]["classifications"][0])
        self.assertEqual((lines["mitigate_before"], lines["mitigate_after"]), (ur.BUDGET_DOWNSTREAM_MITIGATE_BEFORE, ur.BUDGET_DOWNSTREAM_MITIGATE_AFTER))
        self.assertTrue(lines["before_signal"].endswith(ur.BUDGET_DOWNSTREAM_BEFORE))
        # A spec that forbids disruption keeps the catalogue's row: the budget is the thing to fix.
        strict = copy.deepcopy(READS["seeded-a"]["pdbs"])
        strict[0]["spec"]["maxUnavailable"] = 0
        [row] = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pdbs": strict}) if s["category"] == "pdb"]
        self.assertEqual((row["budget_downstream"], entries(row)), (False, {(1, ur.HIGH)}))
        self.assertTrue(row["classifications"][0]["detail"].startswith("budget inference-server; drain held by the budget on pinned-inference-pool"))
        self.assertEqual(ur.mitigation_lines(row, row["classifications"][0])["mitigate_before"], ur.MITIGATIONS[1]["mitigate_before"])
        # Over the hour with the metric at zero (a stockout, a slow boot): the budget held nothing.
        stockout = copy.deepcopy(ops_for("seeded-a"))
        metric(next(o for o in stockout if "pinned-inference-pool" in o["targetLink"]), ur.OPERATION_METRIC_PDB_DELAY, 0)
        rows = [s for s in symptoms_of("seeded-a", ops=stockout) if s["category"] == "pdb"]
        self.assertNotIn("drain held", rows[0]["classifications"][0]["detail"])
        # Without metrics the hour-per-node estimate speaks, and says it is an estimate.
        bare = copy.deepcopy(ops_for("seeded-a"))
        next(o for o in bare if "pinned-inference-pool" in o["targetLink"]).pop("progress")
        rows = [s for s in symptoms_of("seeded-a", ops=bare) if s["category"] == "pdb"]
        self.assertEqual(rows[0]["classifications"][0]["detail"], f"{downstream}; drain held by the budget on pinned-inference-pool (estimated from the operation's duration, 63 min over 1 node(s); no progress metrics)")
        self.assertTrue(rows[0]["classifications"][0]["evidence"].endswith(f"over 1 node(s); {ur.NO_PROGRESS_METRICS_TEXT}"))
        # The pool autoscaled since: three nodes now, one upgraded. The metrics count the one.
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        pinned = next(n for n in nodes if n["metadata"]["labels"]["cloud.google.com/gke-nodepool"] == "pinned-inference-pool")
        for suffix in ("new1", "new2"):
            extra = copy.deepcopy(pinned)
            extra["metadata"]["name"] = f"{pinned['metadata']['name']}-{suffix}"
            nodes.append(extra)
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "nodes": nodes}) if s["category"] == "pdb"]
        self.assertIn("took 63 min over 1 node(s); NODE_PDB_DELAY_SECONDS 3598 s", rows[0]["classifications"][0]["evidence"])
        self.assertIn("measured by GKE", rows[0]["classifications"][0]["detail"])
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "nodes": nodes}, ops=bare) if s["category"] == "pdb"]
        self.assertNotIn("drain held", rows[0]["classifications"][0]["detail"])  # the estimate over three nodes does not cross

    def test_entry_14_reads_gate_and_cgroup_mode_from_the_same_replica(self):
        # A sibling OOM-killed on a touched cgroup v1 pool must not lend its drain to the replica on an
        # untouched cgroup v2 pool: the pool that supplies the mode supplies the gate.
        cluster = cluster_doc("seeded-a")
        cluster["nodePools"][0]["config"]["effectiveCgroupMode"] = ur.CGROUP_V1_MODE  # default-pool on v1, touched
        ops = [o for o in ops_for("seeded-a") if "idle-batch-pool" not in o["targetLink"]]  # idle-batch-pool (v2) untouched
        on_v1_touched = pod("jvm-aaaaa", images=["eclipse-temurin:8u302-jre"], statuses=[oom()], node="gke-seeded-a-default-pool-62ac8ee0-d595")
        on_v2_untouched = pod("jvm-zzzzz", images=["eclipse-temurin:8u302-jre"], statuses=[oom()], node="gke-seeded-a-idle-batch-pool-a5fd3288-q4ts")
        for p in (on_v1_touched, on_v2_untouched):
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "jvm-rs"}]
        for first, second in ((on_v1_touched, on_v2_untouched), (on_v2_untouched, on_v1_touched)):
            reads = {"pods": [first, second], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}
            [row] = ur.collect_symptoms(cluster, reads, ops, SINCE)
            self.assertEqual(entries(row), {(14, ur.MEDIUM)}, f"order {first['metadata']['name']}, {second['metadata']['name']}")
            self.assertIn("14 or 15 on cgroup v2", row["classifications"][0]["detail"])

    def test_merged_row_reads_every_replicas_containers(self):
        # One replica carries the CUDA driver error, the other a plain exit: entry 18 whatever the order.
        cuda = pod("gpu-aaaaa", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "message": "CUDA Error 803: system has unsupported display driver / cuda driver combination"}}}])
        plain = pod("gpu-zzzzz", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "message": "exit status 1"}}}])
        for p in (cuda, plain):
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "gpu-rs"}]
        for first, second in ((cuda, plain), (plain, cuda)):
            [row] = self.classify(pods=[first, second])
            self.assertEqual(entries(row), {(18, ur.HIGH)}, f"order {first['metadata']['name']}, {second['metadata']['name']}")
            self.assertEqual(len(row["containers"]), 2)
        # And an OOM kill on the second-listed replica is still an OOM row.
        healthy_exit = pod("mem-aaaaa", statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "Error", "exitCode": 1}}}])
        killed = pod("mem-zzzzz", images=["eclipse-temurin:8u302-jre"], statuses=[oom()])
        for p in (healthy_exit, killed):
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "mem-rs"}]
        for first, second in ((healthy_exit, killed), (killed, healthy_exit)):
            [row] = self.classify(pods=[first, second])
            self.assertEqual(entries(row), {(14, ur.HIGH)}, f"order {first['metadata']['name']}, {second['metadata']['name']}")

    def test_merged_event_row_dates_from_the_earliest_event(self):
        early = event("Unhealthy", "probe failed", name="web-aaaaa", namespace="apps", last="2026-10-08T12:00:00Z")
        early["firstTimestamp"] = "2026-10-07T06:00:00Z"
        late = event("Unhealthy", "probe failed", name="web-zzzzz", namespace="apps", last="2026-10-08T13:00:00Z")
        late["firstTimestamp"] = "2026-10-08T12:30:00Z"
        rs = {"kind": "ReplicaSet", "metadata": {"name": "web-rs", "namespace": "apps", "ownerReferences": [{"kind": "Deployment", "name": "web"}]}}
        pods = [pod("web-aaaaa", namespace="apps"), pod("web-zzzzz", namespace="apps")]
        for p in pods:
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "web-rs"}]
            p["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
            p["status"]["phase"] = "Running"
        for first, second in ((early, late), (late, early)):
            reads = {"pods": pods, "nodes": READS["seeded-a"]["nodes"], "events": [first, second], "pdbs": [], "owners": [rs]}
            [row] = ur.collect_symptoms(cluster_doc("seeded-a"), reads, ops_for("seeded-a"), SINCE)
            self.assertEqual((row["object"], row["first_seen"], row["onset"], row["last_seen"]), ("apps/Deployment/web", "2026-10-07T06:00:00Z", "2026-10-07T06:00:00Z", "2026-10-08T13:00:00Z"))

    def test_pod_caught_mid_start_is_not_a_symptom(self):
        young = pod("fresh", statuses=[{"name": "c0", "state": {"waiting": {"reason": "ContainerCreating"}}, "restartCount": 0}])
        young["status"]["startTime"] = "2026-10-08T17:55:00Z"
        young["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T17:55:00Z"}]
        starting: list[str] = []
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [young], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW, starting=starting)
        self.assertEqual((rows, starting), ([], ["apps/fresh"]))
        # Older than the grace, or restarted, it is a symptom.
        young["status"]["startTime"] = "2026-10-08T17:00:00Z"
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [young], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW)
        self.assertEqual([r["reason"] for r in rows], ["ContainerCreating"])
        young["status"]["startTime"] = "2026-10-08T17:55:00Z"
        young["status"]["containerStatuses"][0]["restartCount"] = 2
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [young], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW)
        self.assertEqual(len(rows), 1)
        # Bound, with no container status yet (the kubelet has not reported): starting inside the
        # grace, a bare `Pending` symptom past it.
        bound = pod("bound", phase="Pending", statuses=[])
        bound["metadata"]["creationTimestamp"] = "2026-10-08T17:55:00Z"
        bound["status"]["conditions"] = [{"type": "PodScheduled", "status": "True"}]
        starting = []
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [bound], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW, starting=starting)
        self.assertEqual((rows, starting), ([], ["apps/bound"]))
        bound["metadata"]["creationTimestamp"] = "2026-10-08T17:00:00Z"
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [bound], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW)
        self.assertEqual([r["reason"] for r in rows], ["Pending"])
        # A pod held by scheduling gates (a queue admission controller's) waits for admission at any
        # age: no row, no guard, listed as gated; nor does it stand as a failing pod for event text.
        queued = pod("queued", phase="Pending", statuses=[])
        queued["metadata"]["creationTimestamp"] = "2026-10-01T00:00:00Z"
        queued["spec"]["schedulingGates"] = [{"name": "kueue.x-k8s.io/admission"}]
        queued["status"]["conditions"] = [{"type": "PodScheduled", "status": "False", "reason": "SchedulingGated", "message": "Scheduling is blocked due to non-empty scheduling gates"}]
        gated = []
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [queued], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW, gated=gated)
        self.assertEqual((rows, gated), ([], ["apps/queued"]))
        resolver = ur.Resolver([queued], [], [])
        self.assertEqual(ur._api_set_failures([queued], [], resolver), ({}, {}))
        # Nor does a pod still starting inside the grace: given the clock, the API-set test skips it as
        # the symptom pass does, so a scheduler or kubelet Warning event on it keeps its own grade
        # rather than reading as agreed by the API server; without the clock it would count.
        fresh = pod("fresh", phase="Pending", statuses=[{"name": "c0", "state": {"waiting": {"reason": "ContainerCreating"}}, "restartCount": 0}])
        fresh["metadata"]["creationTimestamp"] = "2026-10-08T17:58:00Z"
        fresh["status"]["startTime"] = "2026-10-08T17:58:00Z"
        fresh["status"]["conditions"] = [{"type": "PodScheduled", "status": "True"}]
        resolver = ur.Resolver([fresh], [], [])
        self.assertEqual(ur._api_set_failures([fresh], [], resolver, now=NOW), ({}, {}))
        self.assertTrue(ur._api_set_failures([fresh], [], resolver)[0])
        warned = event("FailedScheduling", "0/4 nodes are available: 4 Insufficient cpu.", kind="Pod", name="fresh", namespace="apps")
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [fresh], "nodes": READS["seeded-a"]["nodes"], "events": [warned], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW)
        self.assertTrue(rows)
        self.assertTrue(all(c["confidence"] == ur.MEDIUM and ur.FROM_EVENT_TEXT_DETAIL.format(source="event text") in c["detail"] for r in rows for c in r["classifications"]), rows)

    def test_a_budget_the_controller_counts_no_pod_for_is_no_symptom(self):
        # A budget at zero with expectedPods 0 (a Deployment scaled to zero during the window, its pods
        # still terminating on the drained pool): the controller counts no pod, so the budget blocks
        # no drain and files no row on either leg, as `budget_shapes` grades it.
        pdbs = copy.deepcopy(READS["seeded-a"]["pdbs"])
        for budget in pdbs:
            if budget["metadata"]["name"] == "inference-server":
                budget["status"] = {"disruptionsAllowed": 0, "expectedPods": 0, "currentHealthy": 0, "desiredHealthy": 0}
        self.assertEqual([s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pdbs": pdbs}) if s["category"] == "pdb" and s["object"].endswith("/inference-server")], [])
        self.assertTrue([s for s in symptoms_of("seeded-a") if s["category"] == "pdb" and s["object"].endswith("/inference-server")])

    def test_pending_pod_preference_on_a_custom_label_gates_on_that_pool(self):
        # inference-server pins `seeded-role: pinned-inference`, a label only pinned-inference-pool's node carries.
        pools_only_default = [o for o in ops_for("seeded-a") if "/nodePools/default-pool" in o["targetLink"]]
        rows = by_object(symptoms_of("seeded-a", ops=pools_only_default), INFERENCE, "pending")
        self.assertEqual({(c["entry"], c["confidence"]) for c in rows[0]["classifications"]}, {(2, ur.MEDIUM)})
        pinned_only = [o for o in ops_for("seeded-a") if "/nodePools/pinned-inference-pool" in o["targetLink"]]
        rows = by_object(symptoms_of("seeded-a", ops=pinned_only), INFERENCE, "pending")
        self.assertIn((2, ur.HIGH), {(c["entry"], c["confidence"]) for c in rows[0]["classifications"]})
        labels = ur.pool_labels(cluster_doc("seeded-a"), READS["seeded-a"]["nodes"])
        self.assertEqual(labels[("seeded-role", "pinned-inference")], {"pinned-inference-pool"})
        self.assertEqual(ur._selector_pools({"seeded-role": "pinned-inference"}, labels), {"pinned-inference-pool"})
        self.assertEqual(ur._selector_pools({"no-such-label": "x"}, labels), set())
        # A label every node carries pins nothing, also beside a labelled pool at zero nodes.
        self.assertEqual(ur._selector_pools({"kubernetes.io/os": "linux"}, labels), set())
        idle = cluster_doc("seeded-a")
        idle["nodePools"].append({"name": "burst-pool", "version": "1.35.8-gke.1380001", "config": {"labels": {"workload": "burst"}}})
        with_idle = ur.pool_labels(idle, READS["seeded-a"]["nodes"])
        self.assertEqual(with_idle[("workload", "burst")], {"burst-pool"})
        self.assertEqual(ur._selector_pools({"kubernetes.io/os": "linux"}, with_idle), set())
        self.assertEqual(ur._selector_pools({"workload": "burst"}, with_idle), {"burst-pool"})
        # One pool: a pin by the pool label itself counts (it is a preference by definition), a
        # label every node carries still pins nothing.
        one = {("cloud.google.com/gke-nodepool", "default-pool"): {"default-pool"}, ("kubernetes.io/os", "linux"): {"default-pool"}, ("seeded-role", "web"): {"default-pool"}}
        self.assertEqual(ur._pinned_pools([{"cloud.google.com/gke-nodepool": ["default-pool"]}], one), {"default-pool"})
        self.assertEqual(ur._pinned_pools([{"kubernetes.io/os": ["linux"]}], one), set())
        self.assertEqual(ur._pinned_pools([{"seeded-role": ["web"]}], one), set())
        nodes = READS["seeded-a"]["nodes"]
        # The same pin spelled as a required nodeAffinity term, on the pool label or on the custom
        # label: read like the selector, so only the pinned pool's operation opens the gate.
        for key, value in (("cloud.google.com/gke-nodepool", "pinned-inference-pool"), ("seeded-role", "pinned-inference")):
            gpu = pod("trainer", scheduled_message="0/4 nodes are available: 1 Insufficient nvidia.com/gpu, 3 node(s) didn't match Pod's node affinity/selector.")
            gpu["spec"]["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchExpressions": [{"key": key, "operator": "In", "values": [value]}]}]}}}
            self.assertEqual(ur.pod_pins(gpu["spec"]), [{key: [value]}])
            [row] = symptoms_of("seeded-a", reads={"pods": [gpu], "nodes": nodes, "events": [], "pdbs": []}, ops=pools_only_default)
            self.assertEqual(entries(row), {(18, ur.MEDIUM)}, key)
            self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
            [row] = symptoms_of("seeded-a", reads={"pods": [gpu], "nodes": nodes, "events": [], "pdbs": []}, ops=pinned_only)
            self.assertEqual(entries(row), {(18, ur.HIGH)}, key)
        # Several terms are alternatives; a term's expressions and the nodeSelector are conjoined.
        spec = {"nodeSelector": {"seeded-role": "pinned-inference"}, "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchExpressions": [{"key": "cloud.google.com/gke-nodepool", "operator": "In", "values": ["default-pool", "idle-batch-pool"]}]}, {"matchExpressions": [{"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64"]}, {"key": "x", "operator": "Exists"}]}]}}}}
        self.assertEqual(ur.pod_pins(spec), [{"cloud.google.com/gke-nodepool": ["default-pool", "idle-batch-pool"], "seeded-role": ["pinned-inference"]}, {"kubernetes.io/arch": ["amd64"], "seeded-role": ["pinned-inference"]}])
        self.assertEqual(ur._pinned_pools(ur.pod_pins(spec), labels), {"pinned-inference-pool"})
        # A pod pinned only by a label every node carries counts any upgraded pool, as an unpinned one.
        plain = pod("web", scheduled_message="0/4 nodes are available: 4 Insufficient cpu.", node_selector={"kubernetes.io/os": "linux"})
        [row] = symptoms_of("seeded-a", reads={"pods": [plain], "nodes": nodes, "events": [], "pdbs": []}, ops=pools_only_default)
        self.assertEqual(entries(row), {(2, ur.HIGH)})
        # An event charged to an owner whose template pins through affinity reads the owner's pin.
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        payments = next(w for w in workloads if w["metadata"]["name"] == "payments-api")
        payments["spec"]["template"]["spec"]["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchExpressions": [{"key": "cloud.google.com/gke-nodepool", "operator": "In", "values": ["pinned-inference-pool"]}]}]}}}
        pods = [p for p in READS["seeded-a"]["pods"] if "payments-api" not in p["metadata"]["name"]]
        events = [event("FailedScheduling", "0/4 nodes are available: 4 Insufficient cpu.", name="payments-api-79b77b8c67-gone1", namespace="seeded-debug")]
        [row] = by_object(symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods, "workloads": workloads, "events": events}, ops=pools_only_default), PAYMENTS)
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        self.assertEqual((entries(row), row["node_pins"]), ({(2, ur.MEDIUM)}, [{"cloud.google.com/gke-nodepool": ["pinned-inference-pool"]}]))

    def test_single_pool_cluster_keeps_an_explicit_pool_pin(self):
        # seeded-a reduced to default-pool: nodes, operations and pods pinned by the pool label.
        nodes = [n for n in READS["seeded-a"]["nodes"] if n["metadata"]["labels"]["cloud.google.com/gke-nodepool"] == "default-pool"]
        cluster = cluster_doc("seeded-a")
        cluster["nodePools"] = [p for p in cluster["nodePools"] if p["name"] == "default-pool"]
        ops = [o for o in ops_for("seeded-a") if "/nodePools/default-pool" in o["targetLink"] or o["operationType"] == "UPGRADE_MASTER"]
        labels = ur.pool_labels(cluster, nodes)
        self.assertEqual(ur._pinned_pools([{"cloud.google.com/gke-nodepool": ["default-pool"]}], labels), {"default-pool"})
        # (a) A zero-allowance budget whose covered pods are node-less replicas created after the
        # drain ended, pinned by the pool label: linked to the pool, the hold filed.
        pods = []
        for i in range(2):
            replica = pod(f"web-6d5f8b7c9-r{i}", namespace="seeded-capacity", scheduled_message="0/2 nodes are available: 2 Insufficient cpu.", node_selector={"cloud.google.com/gke-nodepool": "default-pool"})
            replica["metadata"]["labels"] = {"app": "inference-server"}
            replica["metadata"]["creationTimestamp"] = "2026-10-07T05:00:00Z"
            pods.append(replica)
        reads = {"pods": pods, "nodes": nodes, "events": [], "pdbs": READS["seeded-a"]["pdbs"], "owners": [], "workloads": []}
        rows = [s for s in ur.collect_symptoms(cluster, reads, ops, SINCE) if s["category"] == "pdb"]
        self.assertEqual([(r["pools"], r["upgraded_pools"]) for r in rows], [(["default-pool"], ["default-pool"])])
        # (b) An event row carrying its owner's template pin by the pool label: the gate opens when
        # that pool was upgraded, and stays closed when only the control plane was.
        workloads = copy.deepcopy([w for w in READS["seeded-a"]["workloads"] if w["metadata"]["name"] == "payments-api"])
        workloads[0]["spec"]["template"]["spec"]["nodeSelector"] = {"cloud.google.com/gke-nodepool": "default-pool"}
        events = [event("FailedScheduling", "0/2 nodes are available: 2 Insufficient cpu.", name="payments-api-79b77b8c67-gone1", namespace="seeded-debug")]
        reads = {"pods": [], "nodes": nodes, "events": events, "pdbs": [], "owners": READS["seeded-a"]["owners"], "workloads": workloads}
        [row] = by_object(ur.collect_symptoms(cluster, reads, ops, SINCE), PAYMENTS)
        self.assertNotIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        [row] = by_object(ur.collect_symptoms(cluster, reads, [o for o in ops if o["operationType"] == "UPGRADE_MASTER"], SINCE), PAYMENTS)
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        # (c) An injected dropped-label entry grades against the pinned pool's minor, not the control
        # plane's: the pool at 1.23 has not dropped a label lost at 1.24.
        old = copy.deepcopy(cluster)
        old["nodePools"][0]["version"] = "1.23.17-gke.1700"
        reads = {"pods": [pod("on-master", scheduled_message="0/2 nodes are available: 2 node(s) didn't match Pod's node affinity/selector.", node_selector={"node-role.kubernetes.io/master": "", "cloud.google.com/gke-nodepool": "default-pool"})], "nodes": nodes, "events": [], "pdbs": [], "owners": []}
        with mock.patch.dict(ur.DROPPED_NODE_LABELS, {"node-role.kubernetes.io/master": (1, 24)}):
            [row] = ur.collect_symptoms(old, reads, ops, SINCE)
        self.assertEqual(entries(row), {(12, ur.MEDIUM)})
        self.assertEqual(row["classifications"][0]["detail"], f"no node carries cloud.google.com/gke-nodepool=default-pool,node-role.kubernetes.io/master=; {ur.LABEL_NOT_DROPPED_TEXT}")

    def test_cluster_universal_selector_does_not_link_a_budget_to_every_pool(self):
        # Every covered replica unplaced and pinned only by `kubernetes.io/os: linux`, the template too:
        # the label names every pool, so it names none, and the drain that was running when the
        # displaced replicas were created is the budget's pool evidence.
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        for p in pods:
            if p["metadata"]["name"].startswith("inference-server"):
                p["spec"]["nodeSelector"], p["spec"]["nodeName"] = {"kubernetes.io/os": "linux"}, None
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        next(w for w in workloads if w["metadata"]["name"] == "inference-server")["spec"]["template"]["spec"]["nodeSelector"] = {"kubernetes.io/os": "linux"}
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods, "workloads": workloads}) if s["category"] == "pdb"]
        self.assertEqual([(r["pools"], r["upgraded_pools"]) for r in rows], [(["pinned-inference-pool"], ["pinned-inference-pool"])])
        self.assertNotIn("default-pool", rows[0]["classifications"][0]["evidence"])
        # The same with a labelled pool at zero nodes in the cluster record.
        idle = cluster_doc("seeded-a")
        idle["nodePools"].append({"name": "burst-pool", "version": "1.35.8-gke.1380001", "config": {"labels": {"workload": "burst"}}})
        rows = [s for s in ur.collect_symptoms(idle, {**READS["seeded-a"], "pods": pods, "workloads": workloads}, ops_for("seeded-a"), SINCE) if s["category"] == "pdb"]
        self.assertEqual([r["upgraded_pools"] for r in rows], [["pinned-inference-pool"]])


    def test_pre_existing_sibling_proves_an_ambiguous_rows_age(self):
        # One replica crash-looping on an untouched pool since before the window, one recreated by the
        # default-pool drain on a touched cgroup v2 node: the row predates the upgrade, whatever the order.
        ops = [o for o in ops_for("seeded-a") if "idle-batch-pool" not in o["targetLink"]]
        old = pod("jvm-aaaaa", images=["eclipse-temurin:8u302-jre"], statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-10-08T17:00:00Z"}}, "restartCount": 40}], node="gke-seeded-a-idle-batch-pool-a5fd3288-q4ts")
        old["status"]["startTime"] = "2026-09-20T00:00:00Z"
        old["metadata"]["creationTimestamp"] = "2026-09-20T00:00:00Z"
        old["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T17:00:01Z"}]
        new = pod("jvm-zzzzz", images=["eclipse-temurin:8u302-jre"], statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-10-08T17:30:00Z"}}, "restartCount": 12}], node="gke-seeded-a-default-pool-62ac8ee0-d595")
        new["status"]["startTime"] = "2026-10-07T04:05:00Z"
        new["metadata"]["creationTimestamp"] = "2026-10-07T04:05:00Z"
        new["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T17:30:01Z"}]
        for p in (old, new):
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "jvm-rs"}]
        first_op = datetime(2026, 10, 6, 4, 22, 12, tzinfo=timezone.utc)
        for first, second in ((old, new), (new, old)):
            reads = {"pods": [first, second], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}
            [row] = ur.collect_symptoms(cluster_doc("seeded-a"), reads, ops, SINCE)
            for baseline in (None, []):
                ur.mark_since([row], baseline, first_op)
                self.assertEqual((row["new_pods"], row["pre_existing_pods"], row["predates_upgrade"], row.get("recreated_only")), (["jvm-zzzzz"], ["jvm-aaaaa"], True, None), f"order {first['metadata']['name']} first, baseline {baseline!r}")
                self.assertIn("; 1 new since the operation (e.g. jvm-zzzzz)", row["classifications"][0]["evidence"])
                self.assertIn("; 1 pre-existing since 2026-09-20T00:00:00Z (e.g. jvm-aaaaa)", row["classifications"][0]["evidence"])

    def test_entry_3_every_replica_unavailable_during_one_pool_operation(self):
        # inventory-api's one replica went unavailable inside the default-pool drain (04:02 to 04:12 on
        # 10-07) and sits on a default-pool node: entry 3, high, an Error, keyed by the operation.
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        inventory = next(w for w in workloads if w["metadata"]["name"] == "inventory-api")
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["lastTransitionTime"], cond["message"] = "2026-10-07T04:08:00Z", "Deployment does not have minimum availability."
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        replica = next(p for p in pods if p["metadata"]["name"].startswith("inventory-api-"))
        replica["spec"]["nodeName"] = "gke-seeded-a-default-pool-62ac8ee0-d595"
        reads = {**READS["seeded-a"], "workloads": workloads, "pods": pods}
        # The catalogue's floor: a workload of one replica is never entry 3 (its displaced replica
        # is entry 2, or its budget entry 1); the fixture Deployment has one, so the test gives it two.
        inventory["spec"]["replicas"] = 1
        self.assertEqual([s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == ur.CATEGORY_UNAVAILABLE], [])
        # Nor is it entry 3 when the drain's evicted pod is still listed beside its Pending replacement
        # (Terminating under its grace period, or Failed and not yet collected): the floor is the spec's
        # count, never the pod list's length.
        leftover = copy.deepcopy(replica)
        leftover["metadata"]["name"] = replica["metadata"]["name"] + "-old"
        leftover["metadata"]["deletionTimestamp"] = "2026-10-07T04:05:00Z"
        leftover["status"]["phase"] = "Failed"
        pods.append(leftover)
        self.assertEqual([s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == ur.CATEGORY_UNAVAILABLE], [])
        pods.remove(leftover)
        inventory["spec"]["replicas"] = 2
        [row] = [s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == ur.CATEGORY_UNAVAILABLE]
        self.assertEqual((row["object"], row["pool"], row["all_in_pool"], row["pods"]), ("seeded-stall/Deployment/inventory-api", "default-pool", True, [replica["metadata"]["name"]]))
        self.assertEqual(entries(row), {(3, ur.HIGH)})
        self.assertEqual(row["classifications"][0]["evidence"], "Available=False since 2026-10-07T04:08:00Z during UPGRADE_NODES operation-1791345747420-340e78e6-3868-4267-a04b-9db624275fa3 on default-pool (2026-10-07T04:02:27Z to 2026-10-07T04:12:09Z); all 1 pod(s) on pool default-pool")
        self.assertEqual(row["classifications"][0]["detail"], ur.SPREAD_POOL_DETAIL)
        self.assertIn("|op=operation-1791345747420", ur.symptom_key(row))
        self.assertEqual(ur._symptom_severity(row), ur.SEVERITY_ERROR)
        # On the untouched idle-batch-pool node in the same zone: the drained zone held every
        # replica, the pool did not; medium.
        replica["spec"]["nodeName"] = "gke-seeded-a-idle-batch-pool-a5fd3288-q4ts"
        [row] = [s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == ur.CATEGORY_UNAVAILABLE]
        self.assertEqual(entries(row), {(3, ur.MEDIUM)})
        self.assertTrue(row["classifications"][0]["evidence"].endswith("; all 1 pod(s) in zone us-central1-a (pools idle-batch-pool)"))
        # In another zone: not this operation's doing.
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        elsewhere = copy.deepcopy(nodes[0])
        elsewhere["metadata"]["name"] = "gke-seeded-a-far-pool-00000000-zzzz"
        elsewhere["metadata"]["labels"]["cloud.google.com/gke-nodepool"] = "far-pool"
        elsewhere["metadata"]["labels"]["topology.kubernetes.io/zone"] = "us-central1-b"
        replica["spec"]["nodeName"] = elsewhere["metadata"]["name"]
        self.assertEqual([s for s in symptoms_of("seeded-a", reads={**reads, "nodes": nodes + [elsewhere]}) if s["category"] == ur.CATEGORY_UNAVAILABLE], [])
        # A transition outside every pool operation's span is not entry 3.
        replica["spec"]["nodeName"] = "gke-seeded-a-default-pool-62ac8ee0-d595"
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["lastTransitionTime"] = "2026-10-07T18:27:18Z"
        self.assertEqual([s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == ur.CATEGORY_UNAVAILABLE], [])
        # A StatefulSet carries no condition: no ready replica, every pod recreated inside the span.
        ledger_db = {"kind": "StatefulSet", "metadata": {"name": "ledger-db", "namespace": "seeded-stall"}, "spec": {"template": {"spec": {"containers": [{"name": "db", "image": "postgres:16"}]}}}, "status": {"replicas": 2, "readyReplicas": 0}}
        members = []
        for ordinal in (0, 1):
            member = pod(f"ledger-db-{ordinal}", namespace="seeded-stall", statuses=[waiting("CrashLoopBackOff")])
            member["metadata"]["ownerReferences"] = [{"kind": "StatefulSet", "name": "ledger-db"}]
            member["metadata"]["creationTimestamp"] = member["status"]["startTime"] = "2026-10-07T04:05:00Z"
            members.append(member)
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "workloads": [ledger_db], "pods": members}) if s["category"] == ur.CATEGORY_UNAVAILABLE]
        self.assertEqual([(r["object"], entries(r), r["onset"]) for r in rows], [("seeded-stall/StatefulSet/ledger-db", {(3, ur.HIGH)}, "2026-10-07T04:05:00Z")])
        # One member evicted and still Pending with no node: the drain running when it was created
        # places it on the pool, so every replica still counts as on the drained pool.
        members[1]["spec"]["nodeName"] = None
        members[1]["status"] = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/4 nodes are available: 4 Insufficient cpu."}], "containerStatuses": []}
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "workloads": [ledger_db], "pods": members}) if s["category"] == ur.CATEGORY_UNAVAILABLE]
        self.assertEqual([(entries(r), r["all_in_pool"]) for r in rows], [({(3, ur.HIGH)}, True)])
        # The same displaced replica for the Deployment leg.
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["lastTransitionTime"] = "2026-10-07T04:08:00Z"
        replica["spec"]["nodeName"] = None
        replica["metadata"]["creationTimestamp"] = "2026-10-07T04:06:00Z"
        replica["status"] = {"phase": "Pending", "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/4 nodes are available: 4 Insufficient cpu."}], "containerStatuses": []}
        rows = [s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == ur.CATEGORY_UNAVAILABLE]
        self.assertEqual([(r["object"], entries(r)) for r in rows], [("seeded-stall/Deployment/inventory-api", {(3, ur.HIGH)})])

    def test_entry_5_a_pool_two_minors_behind_for_seven_days(self):
        # Row 5 is graded on the skew's own age, from the run that first recorded it, with no window
        # arithmetic: a daily window grades as a weekly one does; inside seven days, under an open
        # window or an active exclusion, it is Info; a cluster with no policy is never graded; one
        # pool on two kubelet versions is no row (an open operation holds the cluster, a finished one
        # leaves one version).
        gemma = cluster_doc("gemma-gpu-upgraded")
        gemma["nodePools"][0]["version"] = "1.30.5-gke.1000000"  # default-pool two minors behind the control plane
        reads = READS["gemma-gpu-upgraded"]
        skew_text = "pool default-pool at 1.30.5-gke.1000000, control plane at 1.32.13-gke.2427000 (2 minors apart)"
        key = "NodePool/default-pool|version-skew|version skew"
        old = {key: "2026-09-20T18:00:00Z"}
        # The exclusion is active at NOW: held, whatever the age.
        reading = ur.version_skew(gemma, NOW, old)
        self.assertEqual((reading["skews"], reading["state"], reading["standing"][key], reading["overdue"]), ([("default-pool", skew_text)], "exclusion hold-gpu-minor (NO_MINOR_UPGRADES) is active until 2026-10-21T00:00:00Z", True, False))
        self.assertEqual([s for s in ur.collect_symptoms(gemma, reads, [], SINCE, now=NOW, skew_first_seen=old) if s["category"] == ur.CATEGORY_VERSION_SKEW], [])
        # The exclusion over and the skew recorded 32 days before: a row, medium, with its age.
        later = datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc)
        [row] = [s for s in ur.collect_symptoms(gemma, reads, [], SINCE, now=later, skew_first_seen=old) if s["category"] == ur.CATEGORY_VERSION_SKEW]
        self.assertEqual(entries(row), {(5, ur.MEDIUM)})
        self.assertEqual((row["object"], row["system"], row["classifications"][0]["evidence"], row["classifications"][0]["detail"]), ("NodePool/default-pool", True, skew_text, ur.SKEW_AGE_FORMAT.format(days=32, since="2026-09-20T18:00:00Z")))
        self.assertEqual(ur.symptom_key(row), key)
        # Inside the open daily window (03:00-07:00) it is held even when old.
        at_open = datetime(2026, 10, 22, 4, 0, tzinfo=timezone.utc)
        self.assertEqual(ur.version_skew(gemma, at_open, old)["state"], ur.WINDOW_OPEN_STATE)
        self.assertEqual([s for s in ur.collect_symptoms(gemma, reads, [], SINCE, now=at_open, skew_first_seen=old) if s["category"] == ur.CATEGORY_VERSION_SKEW], [])
        # First recorded this run, or six days ago: Info, not graded; at seven days: graded.
        for first_seen, graded in ((None, False), ({key: "2026-10-16T18:00:00Z"}, False), ({key: "2026-10-15T18:00:00Z"}, True)):
            with self.subTest(first_seen=first_seen):
                reading = ur.version_skew(gemma, later, first_seen)
                self.assertEqual((reading["standing"][key], reading["overdue"]), (graded, graded))
                self.assertEqual(len([s for s in ur.collect_symptoms(gemma, reads, [], SINCE, now=later, skew_first_seen=first_seen) if s["category"] == ur.CATEGORY_VERSION_SKEW]), int(graded))
        self.assertEqual(ur.version_skew(gemma, later)["ages"][key], ur.SKEW_AGE_FIRST_FORMAT)
        self.assertEqual(ur.skew_keys(gemma, later), [key])
        # Two kubelet versions within one pool is no row: the describe shows one pool version.
        seeded = cluster_doc("seeded-a")
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        nodes[0]["status"]["nodeInfo"]["kubeletVersion"] = "v1.34.1-gke.1000000"
        self.assertEqual([s for s in ur.collect_symptoms(seeded, {**READS["seeded-a"], "nodes": nodes}, ops_for("seeded-a"), SINCE, now=NOW) if s["category"] == ur.CATEGORY_VERSION_SKEW], [])
        self.assertEqual(ur.version_skew(seeded, NOW)["skews"], [])
        # No maintenance policy: never row 5, however old; the stored set still carries the key.
        bare = cluster_doc("gemma-gpu-upgraded")
        bare.pop("maintenancePolicy")
        bare["nodePools"][0]["version"] = "1.30.5-gke.1000000"
        reading = ur.version_skew(bare, later, old)
        self.assertEqual((reading["overdue"], reading["no_policy"], reading["keys"]), (False, True, [key]))
        self.assertEqual([s for s in ur.collect_symptoms(bare, reads, [], SINCE, now=later, skew_first_seen=old) if s["category"] == ur.CATEGORY_VERSION_SKEW], [])

    def test_entry_14_gates_on_the_oom_pods_own_pool(self):
        # idle-batch-pool (cgroup v2) was not touched this week; default-pool was. The OOM pod on the untouched pool is medium.
        ops = [o for o in ops_for("seeded-a") if "idle-batch-pool" not in o["targetLink"]]
        untouched = pod("jvm", images=["eclipse-temurin:8u302-jre"], statuses=[oom()], node="gke-seeded-a-idle-batch-pool-a5fd3288-q4ts")
        [row] = self.classify(pods=[untouched], ops=ops)
        self.assertEqual(entries(row), {(14, ur.MEDIUM)})
        touched = pod("jvm", images=["eclipse-temurin:8u302-jre"], statuses=[oom()], node="gke-seeded-a-default-pool-62ac8ee0-d595")
        [row] = self.classify(pods=[touched], ops=ops)
        self.assertEqual(entries(row), {(14, ur.HIGH)})
        nodeless = pod("jvm", images=["eclipse-temurin:8u302-jre"], statuses=[oom()], node="unknown-node")
        [row] = self.classify(pods=[nodeless], ops=ops)
        self.assertEqual(entries(row), {(14, ur.MEDIUM)})  # cgroup mode unknown: 14 or 15, medium

    def test_kernel_oomkilling_collapses_against_every_replica_node(self):
        second_node = "gke-seeded-a-default-pool-62ac8ee0-mbzp"
        twin = copy.deepcopy(next(p for p in READS["seeded-a"]["pods"] if p["metadata"]["name"] == "payments-api-79b77b8c67-vfrh9"))
        twin["metadata"]["name"] = "payments-api-79b77b8c67-zzzzz"
        twin["spec"]["nodeName"] = second_node
        kill = copy.deepcopy(next(e for e in READS["seeded-a"]["events"] if e["reason"] == "OOMKilling"))
        kill["involvedObject"]["name"] = second_node
        kill["metadata"]["name"] = "second-node-kill"
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [twin], "events": READS["seeded-a"]["events"] + [kill]}
        symptoms = symptoms_of("seeded-a", reads=reads)
        self.assertEqual([s for s in symptoms if s["reason"] == ur.OOM_NODE_EVENT_REASON], [])
        row = next(s for s in symptoms if s["object"] == PAYMENTS)
        self.assertEqual(set(row["oom_nodes"].values()), {"gke-seeded-a-default-pool-62ac8ee0-d595", second_node})

    def test_entry_1_names_the_held_pool_among_several_touched(self):
        # Spread the budget's pods over default-pool (drained in 9 min) and pinned-inference-pool (held 63 min).
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        running = next(p for p in pods if p["metadata"]["name"] == "inference-server-778b78fdb8-txlv7")
        extra = copy.deepcopy(running)
        extra["metadata"]["name"] = "inference-server-778b78fdb8-extra"
        extra["spec"]["nodeName"] = "gke-seeded-a-default-pool-62ac8ee0-d595"
        rows = [s for s in symptoms_of("seeded-a", reads={**READS["seeded-a"], "pods": pods + [extra]}) if s["category"] == "pdb"]
        self.assertEqual(rows[0]["upgraded_pools"], ["default-pool", "pinned-inference-pool"])
        [c] = rows[0]["classifications"]
        self.assertEqual((c["entry"], c["confidence"]), (1, ur.HIGH))
        self.assertIn("pods on default-pool, pinned-inference-pool; UPGRADE_NODES operation-1791433235916-c1860f09-e11c-4fe1-b75b-40cf815a7e81 on pinned-inference-pool took 63 min", c["evidence"])
        self.assertIn("drain held by the budget on pinned-inference-pool (NODE_PDB_DELAY_SECONDS 3598 s, measured by GKE)", c["detail"])

    def test_timestamps_survive_under_their_own_keys(self):
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        broken = next(n for n in nodes if n["metadata"]["labels"]["cloud.google.com/gke-nodepool"] == "idle-batch-pool")
        for cond in broken["status"]["conditions"]:
            if cond["type"] == "Ready":
                cond["status"], cond["lastTransitionTime"] = "False", "2026-10-08T03:50:00Z"
        reads = {**READS["seeded-a"], "nodes": nodes}
        symptoms = symptoms_of("seeded-a", reads=reads)
        ur.mark_since(symptoms, None)
        node = next(s for s in symptoms if s["category"] == "node")
        self.assertEqual((node["onset"], node["since"]), ("2026-10-08T03:50:00Z", ur.SINCE_FIRST_SEEN))
        self.assertIn("NotReady since 2026-10-08T03:50:00Z after UPGRADE_NODES on idle-batch-pool", node["classifications"][0]["evidence"])
        payments = next(s for s in symptoms if s["object"] == PAYMENTS)
        self.assertTrue(payments["started"])
        self.assertEqual(payments["since"], ur.SINCE_FIRST_SEEN)

    def test_merged_row_is_graded_by_its_strongest_replica_whatever_the_order(self):
        cluster = cluster_doc("seeded-a")
        cluster["nodePools"][1]["config"]["effectiveCgroupMode"] = ur.CGROUP_V1_MODE  # idle-batch-pool on v1
        ops = [o for o in ops_for("seeded-a") if "idle-batch-pool" not in o["targetLink"]]  # untouched
        on_v1 = pod("jvm-aaaaa", images=["eclipse-temurin:8u302-jre"], statuses=[oom()], node="gke-seeded-a-idle-batch-pool-a5fd3288-q4ts")
        on_v2 = pod("jvm-zzzzz", images=["eclipse-temurin:8u302-jre"], statuses=[oom()], node="gke-seeded-a-default-pool-62ac8ee0-d595")
        for p in (on_v1, on_v2):
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "jvm-rs"}]
        for first, second in ((on_v1, on_v2), (on_v2, on_v1)):
            reads = {"pods": [first, second], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}
            [row] = ur.collect_symptoms(cluster, reads, ops, SINCE)
            self.assertEqual(entries(row), {(14, ur.HIGH)}, f"order {first['metadata']['name']}, {second['metadata']['name']}")
        # Entry 2/20 gate: any replica on a touched pool opens it.
        failing_a = pod("pull-aaaaa", statuses=[waiting("ImagePullBackOff")], images=["k8s.gcr.io/pause:3.9"], node="gke-seeded-a-idle-batch-pool-a5fd3288-q4ts")
        failing_b = pod("pull-zzzzz", statuses=[waiting("ImagePullBackOff")], images=["k8s.gcr.io/pause:3.9"], node="gke-seeded-a-default-pool-62ac8ee0-d595")
        for p in (failing_a, failing_b):
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "pull-rs"}]
        for first, second in ((failing_a, failing_b), (failing_b, failing_a)):
            [row] = self.classify(pods=[first, second], ops=ops)
            self.assertNotIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])

    def test_entry_14_high_needs_a_runtime_image_on_a_touched_v2_pool(self):
        jvm = pod("jvm", images=["eclipse-temurin:8u302-jre"], statuses=[oom()])
        [row] = self.classify(pods=[jvm])
        self.assertEqual(entries(row), {(14, ur.HIGH)})
        self.assertIn("runtime image eclipse-temurin:8u302-jre (JDK 8u302 < 8u372)", row["classifications"][0]["evidence"])
        [row] = self.classify(pods=[jvm], ops=[])
        self.assertEqual(entries(row), {(14, ur.MEDIUM)})
        [row] = self.classify(pods=[pod("plain", statuses=[oom()])])
        self.assertEqual(entries(row), {(14, ur.MEDIUM)})

    def test_control_plane_entries_gate_on_a_master_upgrade(self):
        master_only = [o for o in ops_for("seeded-a") if o["operationType"] == "UPGRADE_MASTER"]
        failing = {"kind": "ReplicaSet", "metadata": {"name": "x", "namespace": "apps"}, "status": {"conditions": [{"type": "ReplicaFailure", "status": "True"}]}}
        [row] = self.classify(events=[event("FailedCreate", 'failed calling webhook "gate.example.io"', kind="ReplicaSet")], ops=master_only, owners=[failing])
        self.assertEqual(entries(row), {(7, ur.HIGH)})
        [row] = self.classify(events=[event("FailedCreate", 'failed calling webhook "gate.example.io"', kind="ReplicaSet")], ops=[], owners=[failing])
        self.assertEqual(entries(row), {(7, ur.MEDIUM)})
        self.assertIn(ur.GATE_CLOSED_TEXT, row["classifications"][0]["detail"])
        # A pool-only window does not open the control-plane gate.
        pools_only = [o for o in ops_for("seeded-a") if o["operationType"] == "UPGRADE_NODES"]
        [row] = self.classify(events=[event("FailedCreate", 'failed calling webhook "gate.example.io"', kind="ReplicaSet")], ops=pools_only, owners=[failing])
        self.assertEqual(entries(row), {(7, ur.MEDIUM)})
        [row] = self.classify(events=[event("FailedCreate", 'error: unable to recognize: no matches for kind "FlowSchema"', kind="CronJob")], ops=pools_only)
        self.assertEqual(entries(row), {(6, ur.MEDIUM)})

    def test_symptom_onset_is_read_from_the_object(self):
        pending = pod("waiting", scheduled_message="0/4 nodes are available: 4 Insufficient cpu.")
        pending["status"]["conditions"][0]["lastTransitionTime"] = "2026-10-01T00:00:00Z"
        crashed = pod("crash", statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": "2026-10-08T06:00:00Z"}}}])
        crashed["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-05T00:00:00Z"}]
        crashed["status"]["startTime"] = "2026-10-04T00:00:00Z"
        rows = {s["name"]: s for s in self.classify(pods=[pending, crashed], events=[event("Unhealthy", "probe failed", name="other", last="2026-10-08T12:00:00Z")])}
        self.assertEqual(rows["waiting"]["onset"], "2026-10-01T00:00:00Z")
        # A restarted pod: the earlier of its start and the Ready transition, never the latest crash.
        self.assertEqual(rows["crash"]["onset"], "2026-10-04T00:00:00Z")
        # Not restarted: the Ready transition dates the loss of readiness.
        probe_fail = pod("probe", statuses=[{"name": "c0", "state": {"running": {}}, "restartCount": 0}])
        probe_fail["status"]["startTime"] = "2026-10-04T00:00:00Z"
        probe_fail["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-05T00:00:00Z"}]
        self.assertEqual(self.classify(pods=[probe_fail])[0]["onset"], "2026-10-05T00:00:00Z")
        crashed["status"]["conditions"] = []
        no_condition = {s["name"]: s for s in self.classify(pods=[crashed])}
        self.assertEqual(no_condition["crash"]["onset"], "2026-10-04T00:00:00Z")
        self.assertEqual(rows["other"]["onset"], "2026-10-08T12:00:00Z")


class OwnerResolutionTest(unittest.TestCase):
    def setUp(self):
        self.resolver = ur.Resolver(READS["seeded-a"]["pods"] + READS["gemma-gpu-upgraded"]["pods"], READS["seeded-a"]["owners"] + READS["gemma-gpu-upgraded"]["owners"])

    def test_pod_replicaset_deployment(self):
        self.assertEqual(self.resolver.resolve("seeded-capacity", "Pod", "inference-server-778b78fdb8-cp2pf"), ("Deployment", "inference-server"))
        self.assertEqual(self.resolver.pod_total(INFERENCE), 4)

    def test_pod_job_cronjob(self):
        self.assertEqual(self.resolver.resolve("kubeagents-system", "Pod", "legacy-flowcontrol-tuner-29857980-9r4jr"), ("CronJob", "legacy-flowcontrol-tuner"))

    def test_pod_daemonset_stops_at_the_daemonset(self):
        self.assertEqual(self.resolver.resolve("seeded-shapes", "Pod", "cni-shaped-agent-dpp5t"), ("DaemonSet", "cni-shaped-agent"))

    def test_statefulset_and_bare_pod(self):
        sts_pod = pod("db-0", owner="StatefulSet")
        sts_pod["metadata"]["ownerReferences"][0]["name"] = "db"
        resolver = ur.Resolver([sts_pod, pod("lonely")], [])
        self.assertEqual(resolver.resolve("apps", "Pod", "db-0"), ("StatefulSet", "db"))
        self.assertEqual(resolver.resolve("apps", "Pod", "lonely"), ("Pod", "lonely"))
        # A live bare pod whose name looks like a sibling controller's (`db-1` beside StatefulSet `db`,
        # `web-abcde` beside ReplicaSet `web`, a hand-run debug pod) stays a Pod: the prefix match is
        # for a pod that is gone and known only by an event's name, which a pod the list holds is not.
        bare = [pod("db-1"), pod("web-abcde")]
        resolver = ur.Resolver([sts_pod] + bare, [{"kind": "ReplicaSet", "metadata": {"name": "web", "namespace": "apps"}}], [{"kind": "StatefulSet", "metadata": {"name": "db", "namespace": "apps"}}])
        self.assertEqual((resolver.resolve("apps", "Pod", "db-1"), resolver.resolve("apps", "Pod", "web-abcde")), (("Pod", "db-1"), ("Pod", "web-abcde")))
        self.assertEqual((resolver.resolve("apps", "Pod", "db-7"), resolver.resolve("apps", "Pod", "web-zzzzz")), (("StatefulSet", "db"), ("ReplicaSet", "web")))
        self.assertEqual((resolver.pods_of.get("apps/Pod/db-1"), resolver.pods_of.get("apps/Pod/web-abcde"), resolver.pods_of.get("apps/StatefulSet/db")), (["db-1"], ["web-abcde"], ["db-0"]))

    @staticmethod
    def cut_pod_name(controller, suffix):
        """The pod name that Kubernetes generates for a long controller name:
        58 characters of `<controller>-`, then the five."""
        return f"{controller}-"[:58] + suffix

    @staticmethod
    def owner(kind, name, parent=None):
        return {"kind": kind, "metadata": {"name": name, "namespace": "apps", "ownerReferences": [{"kind": parent[0], "name": parent[1]}] if parent else []}}

    def test_a_gone_pod_whose_name_kubernetes_cut(self):
        """Every pod name here is built by the cut rule (`cut_pod_name`), not typed."""
        deployment = "d" * 50
        replica_set = f"{deployment}-55c6d97c65"
        job, edge_job = "j" * 60, "e" * 58
        resolver = ur.Resolver([], [self.owner("ReplicaSet", replica_set, ("Deployment", deployment)), self.owner("Job", job), self.owner("Job", edge_job), self.owner("Job", "web")])
        gone, gone_job, gone_edge = self.cut_pod_name(replica_set, "q5rwx"), self.cut_pod_name(job, "x7k2p"), self.cut_pod_name(edge_job, "x7k2p")
        self.assertEqual((len(gone), len(gone_job), len(gone_edge)), (63, 63, 63))
        self.assertEqual(resolver.resolve("apps", "Pod", gone), ("Deployment", deployment))
        self.assertEqual(resolver.resolve("apps", "Pod", gone_job), ("Job", job))
        # A name of exactly 58 characters is the first that the generator cuts: no hyphen is left.
        self.assertEqual((gone_edge, resolver.resolve("apps", "Pod", gone_edge)), (edge_job + "x7k2p", ("Job", edge_job)))
        # The five characters must be there: a shorter or longer tail is another name.
        for other in (self.cut_pod_name(job, "x7k2"), self.cut_pod_name(job, "x7k2pz"), self.cut_pod_name(job, "X7K2P")):
            self.assertEqual(resolver.resolve("apps", "Pod", other), ("Pod", other))
        # A controller with a short name has no cut form: a 63-character name that starts with
        # `web-` is not its pod.
        stranger = "web-" + "z" * 54 + "abcde"
        self.assertEqual((len(stranger), resolver.resolve("apps", "Pod", stranger)), (63, ("Pod", stranger)))
        # A StatefulSet names its pods by ordinal, and no generator cuts them.
        long_set = "s" * 60
        resolver = ur.Resolver([], [], [self.owner("StatefulSet", long_set)])
        self.assertEqual(resolver.resolve("apps", "Pod", self.cut_pod_name(long_set, "abcde")), ("Pod", self.cut_pod_name(long_set, "abcde")))

    def test_a_cut_name_that_fits_two_controllers(self):
        # Two ReplicaSets of one Deployment with a long name: the cut name is
        # the same for both, and both lead to the same Deployment.
        deployment = "d" * 57
        sets = [self.owner("ReplicaSet", f"{deployment}-{pod_hash}", ("Deployment", deployment)) for pod_hash in ("55c6d97c65", "7d9f8b6c54")]
        resolver = ur.Resolver([], sets)
        gone = self.cut_pod_name(f"{deployment}-55c6d97c65", "q5rwx")
        self.assertEqual(gone, self.cut_pod_name(f"{deployment}-7d9f8b6c54", "q5rwx"))
        self.assertEqual(resolver.resolve("apps", "Pod", gone), ("Deployment", deployment))
        # Two Jobs whose names differ only after character 58: nothing in the
        # cut name says which one the pod was, so it is charged to neither.
        resolver = ur.Resolver([], [self.owner("Job", "j" * 58 + tail) for tail in ("-a", "-b")])
        gone = self.cut_pod_name("j" * 58 + "-a", "x7k2p")
        self.assertEqual(resolver.resolve("apps", "Pod", gone), ("Pod", gone))

    def test_a_node_owned_mirror_pod_stays_a_pod(self):
        # A static pod's mirror (`kube-proxy-<node>`) is owned by its Node, which controls nothing: it
        # stays a Pod, so its symptom and guard key on the pod rather than on a node name the next pool
        # operation recreates, and it is counted under the pod, not under the node.
        node = "gke-seeded-a-default-pool-62ac8ee0-d595"
        name = f"kube-proxy-{node}"
        mirror = pod(name, namespace="kube-system", owner="Node")
        mirror["metadata"]["ownerReferences"][0]["name"] = node
        mirror["metadata"]["creationTimestamp"] = "2026-10-01T00:00:00Z"
        mirror["status"]["startTime"] = "2026-10-01T00:00:00Z"
        mirror["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T12:00:00Z"}]
        resolver = ur.Resolver([mirror], [])
        key = f"kube-system/Pod/{name}"
        self.assertEqual(resolver.resolve("kube-system", "Pod", name), ("Pod", name))
        self.assertEqual((resolver.pods_of.get(key), resolver.pod_total(key), resolver.pods_of.get(f"kube-system/Node/{node}")), ([name], 1, None))
        rows = ur.collect_symptoms(cluster_doc("seeded-a"), {"pods": [mirror], "nodes": READS["seeded-a"]["nodes"], "events": [], "pdbs": [], "owners": []}, ops_for("seeded-a"), SINCE, now=NOW)
        self.assertEqual([(r["object"], r["owner_kind"]) for r in rows], [(key, "Pod")])
        self.assertEqual([g["id"].rsplit("#", 1)[1] for g in ur.guards_for(SEEDED, rows, "2026-10-08T18:00:00Z")], [key])

    def test_dead_pod_resolves_by_name_prefix(self):
        self.assertEqual(self.resolver.resolve("seeded-capacity", "Pod", "inference-server-778b78fdb8-zzzzz"), ("Deployment", "inference-server"))
        self.assertEqual(self.resolver.resolve("kubeagents-system", "Pod", "legacy-flowcontrol-tuner-29857980-k9k9k"), ("CronJob", "legacy-flowcontrol-tuner"))
        resolver = ur.Resolver([], [], READS["seeded-a"]["workloads"] + [{"kind": "StatefulSet", "metadata": {"name": "db", "namespace": "apps"}}])
        self.assertEqual(resolver.resolve("seeded-shapes", "Pod", "cni-shaped-agent-x1y2z"), ("DaemonSet", "cni-shaped-agent"))
        self.assertEqual(resolver.resolve("apps", "Pod", "db-3"), ("StatefulSet", "db"))
        self.assertEqual(resolver.resolve("apps", "Pod", "db-3x"), ("Pod", "db-3x"))
        reads = {**READS["seeded-a"], "events": [event("FailedAttachVolume", "AttachVolume.Attach failed for volume pv-1", name="inference-server-778b78fdb8-zzzzz", namespace="seeded-capacity")]}
        [row] = [s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == "event"]
        self.assertEqual(row["object"], INFERENCE)

    def test_intermediate_the_read_missed_is_the_top(self):
        resolver = ur.Resolver(READS["seeded-a"]["pods"], [])
        self.assertEqual(resolver.resolve("seeded-capacity", "Pod", "inference-server-778b78fdb8-cp2pf"), ("ReplicaSet", "inference-server-778b78fdb8"))

    def test_replicaset_event_is_charged_to_the_deployment(self):
        reads = {**READS["seeded-a"], "events": [event("FailedCreate", 'Error creating: admission webhook "gate.example.io" denied the request: failed calling webhook "gate.example.io"', kind="ReplicaSet", name="inference-server-778b78fdb8", namespace="seeded-capacity")]}
        [row] = [s for s in symptoms_of("seeded-a", reads=reads) if s["category"] == "event"]
        self.assertEqual(row["object"], INFERENCE)
        self.assertEqual(entries(row), {(7, ur.HIGH)})
        self.assertNotIn(" of ", row["classifications"][0]["evidence"].split(":")[0])

    def test_pod_event_carries_pod_counts(self):
        pods = [p for p in READS["seeded-a"]["pods"] if "inference-server" not in p["metadata"]["name"] or p["status"]["phase"] == "Running"]
        events = [event("Unhealthy", "Readiness probe failed", name=n, namespace="seeded-capacity") for n in ("inference-server-778b78fdb8-txlv7",)]
        reads = {**READS["seeded-a"], "pods": pods, "events": events}
        [row] = by_object(symptoms_of("seeded-a", reads=reads), INFERENCE)
        self.assertEqual(row["category"], "event")
        self.assertEqual(row["classifications"][0]["evidence"], "1 of 1 pods: Unhealthy Readiness probe failed; e.g. inference-server-778b78fdb8-txlv7")

class ShapeTest(unittest.TestCase):
    """Each detector on a captured object from seeded-a's planted shapes,
    plus the cases the captures do not carry."""
    def setUp(self):
        self.shapes = ur.collect_shapes(cluster_doc("seeded-a"), READS["seeded-a"])
        self.by_object = {(s["object"], s["entry"]): s for s in self.shapes}

    def shape(self, obj, entry):
        self.assertIn((obj, entry), self.by_object, sorted(self.by_object))
        return self.by_object[(obj, entry)]

    def test_seeded_a_planted_shapes(self):
        self.assertEqual(sorted(self.by_object), [
            ("PersistentVolume/intree-pd", 19),
            ("seeded-capacity/PodDisruptionBudget/inference-server", 1),
            ("seeded-shapes/CronJob/cuda-pinned-trainer", 18),
            ("seeded-shapes/DaemonSet/cni-shaped-agent", 17),
            ("seeded-shapes/DaemonSet/node-runtime-probe", 13),
            ("seeded-shapes/Deployment/arch-pinned-worker", 12),
            ("seeded-shapes/Deployment/cache-on-emptydir", 4),
            ("seeded-shapes/Deployment/cgroup-blind-jvm", 14),
            ("seeded-shapes/Deployment/legacy-registry-pull", 20),
        ])

    def test_entry_14_cgroup_blind_jvm_on_a_v2_pool(self):
        shape = self.shape("seeded-shapes/Deployment/cgroup-blind-jvm", 14)
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        self.assertEqual(shape["evidence"], "image docker.io/library/eclipse-temurin:8u302-b08-jre (JDK 8u302 < 8u372) on pool default-pool on cgroup v2")

    def test_entry_14_runtime_table(self):
        cases = {
            "eclipse-temurin:8u302-b08-jre": "JDK 8u302 < 8u372",
            "docker.io/library/eclipse-temurin:8u372-b07-jre": None,
            "openjdk:11.0.15-jre": "JDK 11.0.15 < 11.0.16",
            "openjdk:11.0.16-jdk": None,
            "adoptopenjdk:8u292-b10-jre-hotspot": "JDK 8u292 < 8u372",
            "eclipse-temurin:17-jre": None,
            "eclipse-temurin:8-jre": None,
            "openjdk:13.0.2": "JDK 13 predates cgroup v2 support",
            "mcr.microsoft.com/dotnet/runtime:2.1": ".NET 2.1 < 3.1",
            "mcr.microsoft.com/dotnet/aspnet:3.0-alpine": ".NET 3.0 < 3.1",
            "mcr.microsoft.com/dotnet/runtime:3.1": None,
            "mcr.microsoft.com/dotnet/sdk:8.0": None,
            "busybox:1.36": None,
            "registry.example.com:5000/eclipse-temurin:8u302": "JDK 8u302 < 8u372",
        }
        for image, expected in cases.items():
            with self.subTest(image=image):
                self.assertEqual(ur.cgroup_v1_runtime(image), expected)

    def test_entry_14_needs_an_exposed_pool(self):
        cluster = cluster_doc("seeded-a")
        jvm = pod("jvm", images=["eclipse-temurin:8u302-jre"])
        obj = ur._object_of("apps", "Pod", "jvm")
        self.assertEqual(len(ur.runtime_shapes(obj, jvm["spec"], ["default-pool"], cluster)), 1)
        for pool in cluster["nodePools"]:
            pool["config"]["effectiveCgroupMode"] = ur.CGROUP_V1_MODE
            pool["version"] = "1.31.14-gke.2704000"
        [shape] = ur.runtime_shapes(obj, jvm["spec"], ["default-pool"], cluster)
        self.assertIn("pool default-pool on cgroup v1 at 1.31.14-gke.2704000, migrated to v2 at 1.33", shape["evidence"])
        for pool in cluster["nodePools"]:
            pool["version"] = "1.34.12-gke.1011000"
        self.assertEqual(ur.runtime_shapes(obj, jvm["spec"], ["default-pool"], cluster), [])
        # No pod placed yet: every pool is a candidate.
        cluster["nodePools"][1]["config"]["effectiveCgroupMode"] = ur.CGROUP_V2_MODE
        [shape] = ur.runtime_shapes(obj, jvm["spec"], [], cluster)
        self.assertIn("pool idle-batch-pool on cgroup v2", shape["evidence"])

    def test_managed_agents_are_counted_not_reported(self):
        def ds(namespace, name, host_network=True, socket=False):
            volumes = [{"name": "sock", "hostPath": {"path": "/run/containerd/containerd.sock"}}] if socket else []
            return {"kind": "DaemonSet", "metadata": {"name": name, "namespace": namespace}, "spec": {"template": {"metadata": {"labels": {}}, "spec": {"hostNetwork": host_network, "containers": [{"name": "c", "image": "busybox:1.36"}], "volumes": volumes}}}}
        workloads = READS["seeded-a"]["workloads"] + [ds("kube-system", "anetd"), ds("kube-system", "efficiency-daemon", socket=True), ds("gke-gmp-system", "collector"), ds("config-management-system", "otel-agent"), ds("gke-managed-cim", "cim-agent", host_network=False, socket=True)]
        reads = {**READS["seeded-a"], "workloads": workloads}
        shapes, agents = ur.collect_risks(cluster_doc("seeded-a"), reads)
        self.assertEqual(agents, 5)
        self.assertEqual({s["object"] for s in shapes if s["entry"] in (13, 17)}, {"seeded-shapes/DaemonSet/cni-shaped-agent", "seeded-shapes/DaemonSet/node-runtime-probe"})
        guards = ur.risk_guards_for(SEEDED, shapes, "2026-10-08T18:00:00Z")
        self.assertFalse(any(g["namespace"] if "namespace" in g else g["object"].startswith(("kube-system/", "gke-", "config-management-")) for g in guards))
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: home, ur.STORE_HOME_ENV: home}), mock.patch.dict(READS, {"seeded-a": reads}), redirect_stderr(io.StringIO()):
            result = ur.collect(args(), run=FakeFleet(), now=NOW)
        block = ur.render_report(result).split(f"### {SEEDED}")[1]
        self.assertIn(ur.MANAGED_AGENTS_LINE.format(count=5), block)
        self.assertNotIn("kube-system/DaemonSet/anetd", block)

    def test_entry_12_deprecated_label_selector(self):
        shape = self.shape("seeded-shapes/Deployment/arch-pinned-worker", 12)
        self.assertEqual((shape["confidence"], shape["evidence"]), (ur.HIGH, "selector beta.kubernetes.io/arch=amd64"))

    def test_entry_20_retired_registry(self):
        shape = self.shape("seeded-shapes/Deployment/legacy-registry-pull", 20)
        self.assertEqual((shape["confidence"], shape["evidence"], shape["detail"]), (ur.HIGH, "image k8s.gcr.io/pause:3.9", "image host k8s.gcr.io"))

    def test_entry_4_stateful_emptydir(self):
        shape = self.shape("seeded-shapes/Deployment/cache-on-emptydir", 4)
        self.assertEqual((shape["confidence"], shape["evidence"]), (ur.MEDIUM, "emptyDir volume `queue`"))

    def test_entry_18_cuda_pin_on_suspended_cronjob(self):
        shape = self.shape("seeded-shapes/CronJob/cuda-pinned-trainer", 18)
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        self.assertEqual(shape["evidence"], "nvidia.com/gpu requested with image docker.io/nvidia/cuda:12.2.0-base-ubuntu22.04")

    def test_entries_17_and_13_daemonsets(self):
        self.assertEqual(self.shape("seeded-shapes/DaemonSet/cni-shaped-agent", 17)["evidence"], "DaemonSet on hostNetwork")
        self.assertEqual(self.shape("seeded-shapes/DaemonSet/node-runtime-probe", 13)["evidence"], "DaemonSet mounts /run/containerd/containerd.sock (volume `sock`)")
        self.assertNotIn(("seeded-shapes/DaemonSet/cni-shaped-agent", 13), self.by_object)

    def test_entry_1_budget(self):
        # maxUnavailable 1: zero now because the pods are not ready, so a lesser risk.
        shape = self.shape("seeded-capacity/PodDisruptionBudget/inference-server", 1)
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        self.assertIn("allows disruption once its pods are ready", shape["evidence"])
        gemma = {(s["object"], s["entry"]): s for s in ur.collect_shapes(cluster_doc("gemma-gpu-upgraded"), READS["gemma-gpu-upgraded"])}
        budget = gemma[("kubeagents-system/PodDisruptionBudget/gemma-server", 1)]
        self.assertEqual(budget["confidence"], ur.HIGH)
        self.assertIn('disruptionsAllowed=0 by spec {"maxUnavailable": 0} over 1 replica(s)', budget["evidence"])
        pdb = {"kind": "PodDisruptionBudget", "metadata": {"name": "all", "namespace": "seeded-capacity"}, "spec": {"minAvailable": 4, "selector": {"matchLabels": {"app": "inference-server"}}}, "status": {"disruptionsAllowed": 0}}
        [shape] = [s for s in ur.budget_shapes([pdb], READS["seeded-a"]["workloads"]) if s["kind"] == "PodDisruptionBudget"]
        self.assertEqual(shape["confidence"], ur.HIGH)
        pdb["spec"]["minAvailable"] = 3
        [shape] = [s for s in ur.budget_shapes([pdb], READS["seeded-a"]["workloads"]) if s["kind"] == "PodDisruptionBudget"]
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        pdb["spec"] = {"minAvailable": "100%", "selector": {"matchLabels": {"app": "inference-server"}}}
        [shape] = [s for s in ur.budget_shapes([pdb], READS["seeded-a"]["workloads"]) if s["kind"] == "PodDisruptionBudget"]
        self.assertEqual(shape["confidence"], ur.HIGH)

    def test_entry_1_single_replica_behind_a_budget(self):
        pdb = {"kind": "PodDisruptionBudget", "metadata": {"name": "payments", "namespace": "seeded-debug"}, "spec": {"minAvailable": 1, "selector": {"matchLabels": {"app": "payments-api"}}}, "status": {"disruptionsAllowed": 1}}
        shapes = ur.budget_shapes([pdb], READS["seeded-a"]["workloads"])
        self.assertEqual([(s["object"], s["entry"], s["confidence"]) for s in shapes], [("seeded-debug/Deployment/payments-api", 1, ur.HIGH)])
        self.assertIn("one replica behind budget payments", shapes[0]["evidence"])
        # A budget that permits the eviction is no entry-1 risk, whatever the replica count: a chart's
        # `maxUnavailable: 1`, or `minAvailable: 0`. A percentage above zero demands the one pod.
        selector = pdb["spec"]["selector"]
        for permissive in ({"maxUnavailable": 1}, {"minAvailable": 0}):
            self.assertEqual(ur.budget_shapes([{**pdb, "spec": {**permissive, "selector": selector}}], READS["seeded-a"]["workloads"]), [], permissive)
        percent = {**pdb, "spec": {"minAvailable": "50%", "selector": selector}}
        self.assertEqual([(s["object"], s["entry"], s["confidence"]) for s in ur.budget_shapes([percent], READS["seeded-a"]["workloads"])], [("seeded-debug/Deployment/payments-api", 1, ur.HIGH)])
        # A budget whose selector spans several workloads counts their pods together, as its controller
        # does: one that still allows an eviction across the set does not demand the singleton's only
        # pod; one that allows none does. A positive maxUnavailable, by count or by percentage, allows
        # at least one eviction (the controller rounds a percentage up); a minAvailable percentage
        # rounds up to the pods that must stay.
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        payments = next(w for w in workloads if w["metadata"]["name"] == "payments-api")
        payments["spec"]["template"]["metadata"].setdefault("labels", {})["tier"] = "payments"
        sibling = copy.deepcopy(payments)
        sibling["metadata"]["name"] = "payments-worker"
        sibling["spec"]["replicas"] = 3
        workloads.append(sibling)
        shared = {"matchLabels": {"tier": "payments"}}

        def singleton(spec):
            return [(s["object"], s["confidence"]) for s in ur.budget_shapes([{**pdb, "spec": {**spec, "selector": shared}}], workloads) if s["object"].startswith("seeded-debug/Deployment/")]

        for allows_one in ({"minAvailable": 1}, {"minAvailable": 3}, {"minAvailable": "50%"}, {"minAvailable": "75%"}, {"maxUnavailable": 1}, {"maxUnavailable": "25%"}, {"maxUnavailable": "10%"}, {"maxUnavailable": "1%"}):
            self.assertEqual(singleton(allows_one), [], allows_one)
        for allows_none in ({"minAvailable": 4}, {"minAvailable": "100%"}, {"minAvailable": "80%"}, {"maxUnavailable": 0}, {"maxUnavailable": "0%"}):
            self.assertEqual(singleton(allows_none), [("seeded-debug/Deployment/payments-api", ur.HIGH)], allows_none)
        [evidence] = [s["evidence"] for s in ur.budget_shapes([{**pdb, "spec": {"maxUnavailable": 0, "selector": shared}}], workloads) if s["object"] == "seeded-debug/Deployment/payments-api"]
        self.assertIn("covering 4 pod(s)", evidence)
        # The controller's rounding, in the budget's own grade as in the singleton's: a minAvailable
        # percentage rounds up to the pods that must stay, so 50% of one pod, 60% of two or 80% of four
        # allow nothing while 50% of four allows two; with the covered count unknown only 100% does.
        for spec, replicas, expected in (({"minAvailable": "50%"}, 1, True), ({"minAvailable": "60%"}, 2, True), ({"minAvailable": "80%"}, 4, True), ({"minAvailable": "50%"}, 4, False), ({"minAvailable": "50%"}, None, False), ({"minAvailable": "100%"}, None, True), ({"maxUnavailable": "10%"}, 4, False), ({"maxUnavailable": "0%"}, None, True)):
            self.assertEqual(ur._budget_allows_no_disruption(spec, replicas), expected, (spec, replicas))
        at_zero = {**pdb, "spec": {"minAvailable": "80%", "selector": shared}, "status": {"disruptionsAllowed": 0, "expectedPods": 4, "currentHealthy": 4}}
        [budget_shape] = [s for s in ur.budget_shapes([at_zero], workloads) if s["object"] == "seeded-debug/PodDisruptionBudget/payments"]
        self.assertEqual(budget_shape["confidence"], ur.HIGH)
        # The pods the selector covers are counted as the controller counts them: a DaemonSet's (a
        # Job's, a bare pod's) under the same labels join the Deployments' replicas, and the
        # controller's own `expectedPods` wins when it has written it.
        agents = []
        for i in range(3):
            agent = pod(f"node-agent-{i}", namespace="seeded-debug", owner="DaemonSet")
            agent["metadata"]["labels"]["tier"] = "payments"
            agents.append(agent)
        alone = {**pdb, "spec": {"minAvailable": 1, "selector": shared}}
        self.assertEqual([s["object"] for s in ur.budget_shapes([alone], [payments], agents) if s["object"].startswith("seeded-debug/Deployment/")], [])
        [only] = [s for s in ur.budget_shapes([alone], [payments]) if s["object"].startswith("seeded-debug/Deployment/")]
        self.assertIn("covering 1 pod(s)", only["evidence"])
        self.assertEqual([s["object"] for s in ur.budget_shapes([{**alone, "status": {"disruptionsAllowed": 3, "expectedPods": 4}}], [payments]) if s["object"].startswith("seeded-debug/Deployment/")], [])
        [with_agents] = [s for s in ur.budget_shapes([{**pdb, "spec": {"maxUnavailable": 0, "selector": shared}}], [payments], agents) if s["object"].startswith("seeded-debug/Deployment/")]
        self.assertIn("covering 4 pod(s)", with_agents["evidence"])
        # A budget covering no pod blocks no drain: the controller writes expectedPods 0 (and clamps
        # disruptionsAllowed to 0) for a selector matching nothing, and every minAvailable would be
        # vacuously met, so neither leg grades it; a covered Deployment scaled to zero is the same.
        for spec in ({"minAvailable": "50%"}, {"minAvailable": 1}, {"minAvailable": 0}, {"maxUnavailable": 0}):
            self.assertFalse(ur._budget_allows_no_disruption(spec, 0), spec)
        orphan = {**pdb, "spec": {"minAvailable": "50%", "selector": shared}, "status": {"disruptionsAllowed": 0, "expectedPods": 0, "currentHealthy": 0}}
        self.assertEqual(ur.budget_shapes([orphan], []), [])
        scaled_down = copy.deepcopy(payments)
        scaled_down["spec"]["replicas"] = 0
        self.assertEqual(ur.budget_shapes([{**pdb, "spec": {"minAvailable": "50%", "selector": shared}, "status": {"disruptionsAllowed": 0}}], [scaled_down]), [])
        # The singleton leg honours the controller's zero as the budget's legs do: a one-replica
        # Deployment whose budget reads expectedPods 0 (no pod object at read time: a quota refusal, an
        # admission denial) is graded on no leg; only an unknown count falls back to the one replica.
        no_pod_yet = {**pdb, "spec": {"minAvailable": 1, "selector": shared}, "status": {"disruptionsAllowed": 0, "expectedPods": 0, "currentHealthy": 0}}
        self.assertEqual(ur.budget_shapes([no_pod_yet], [payments]), [])
        self.assertEqual((ur._budget_demands_the_only_pod({"minAvailable": 1}, 0), ur._budget_demands_the_only_pod({"minAvailable": 1}, None), ur._budget_demands_the_only_pod({"minAvailable": "50%"}, 0)), (False, True, False))

    def test_entry_19_in_tree_volume_and_class(self):
        pv = self.shape("PersistentVolume/intree-pd", 19)
        self.assertEqual(pv["confidence"], ur.MEDIUM)
        self.assertIn("PD CSI driver add-on enabled", pv["evidence"])
        # GKE's own `standard` class serves gce-pd through CSI migration while the add-on is on.
        self.assertNotIn(("StorageClass/standard", 19), self.by_object)
        cluster = cluster_doc("seeded-a")
        cluster["addonsConfig"]["gcePersistentDiskCsiDriverConfig"] = {"enabled": False}
        high = ur.storage_shapes(READS["seeded-a"]["storage"], cluster)
        self.assertEqual({(s["object"], s["confidence"]) for s in high}, {("PersistentVolume/intree-pd", ur.HIGH), ("StorageClass/standard", ur.HIGH)})

    def test_entry_7_fail_closed_webhook_without_endpoints(self):
        pod_rule = [{"apiGroups": [""], "apiVersions": ["v1"], "resources": ["pods"], "operations": ["CREATE"]}]
        config = {"kind": "ValidatingWebhookConfiguration", "metadata": {"name": "gate"}, "webhooks": [{"name": "gate.example.io", "failurePolicy": "Fail", "rules": pod_rule, "clientConfig": {"service": {"namespace": "apps", "name": "gate"}}}]}
        [shape] = ur.webhook_shapes([config], READS["seeded-a"]["endpointslices"])
        self.assertEqual((shape["object"], shape["entry"], shape["confidence"]), ("ValidatingWebhookConfiguration/gate", 7, ur.HIGH))
        self.assertTrue(shape["evidence"].endswith("timeout 10s, no namespaceSelector; Service apps/gate has no ready endpoint; its rules match CREATE pods"), shape["evidence"])
        # A short timeout or a namespaceSelector is the lesser shape.
        config["webhooks"][0]["timeoutSeconds"] = 3
        [shape] = ur.webhook_shapes([config], READS["seeded-a"]["endpointslices"])
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        config["webhooks"][0]["timeoutSeconds"] = 30
        config["webhooks"][0]["namespaceSelector"] = {"matchExpressions": [{"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["kube-system"]}]}
        [shape] = ur.webhook_shapes([config], READS["seeded-a"]["endpointslices"])
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        self.assertTrue(shape["evidence"].endswith("timeout 30s; Service apps/gate has no ready endpoint; its rules match CREATE pods"), shape["evidence"])
        # Admission applies no namespaceSelector to a cluster-scoped write: the same selector on a
        # hook on the node's registration exempts nothing, and the hook is the full shape. The
        # evidence names the writes, so it tells this hook from the lesser one above.
        on_nodes = copy.deepcopy(config)
        on_nodes["webhooks"][0]["rules"] = [{"apiGroups": [""], "apiVersions": ["v1"], "resources": ["nodes"], "operations": ["CREATE", "UPDATE"], "scope": "Cluster"}]
        [shape] = ur.webhook_shapes([on_nodes], READS["seeded-a"]["endpointslices"])
        self.assertEqual(shape["confidence"], ur.HIGH)
        self.assertTrue(shape["evidence"].endswith("timeout 30s; Service apps/gate has no ready endpoint; its rules match CREATE nodes, UPDATE nodes"), shape["evidence"])
        # The bootstrap RBAC writes a new master's start-up reconciles are blocking writes too, as the
        # readiness report grades them: a ClusterRole write whatever the selector says, so the same
        # selector exempts nothing there either, and a Role write in kube-system or kube-public when
        # the selector admits one on its default labels, short of the full shape behind any selector.
        on_cluster_roles = copy.deepcopy(config)
        on_cluster_roles["webhooks"][0]["rules"] = [{"apiGroups": ["rbac.authorization.k8s.io"], "apiVersions": ["v1"], "resources": ["clusterroles"], "operations": ["CREATE", "UPDATE"], "scope": "Cluster"}]
        [shape] = ur.webhook_shapes([on_cluster_roles], READS["seeded-a"]["endpointslices"])
        self.assertEqual(shape["confidence"], ur.HIGH)
        self.assertTrue(shape["evidence"].endswith("; its rules match CREATE clusterroles, UPDATE clusterroles"), shape["evidence"])
        on_cluster_roles["webhooks"][0]["timeoutSeconds"] = 3
        [shape] = ur.webhook_shapes([on_cluster_roles], READS["seeded-a"]["endpointslices"])
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        self.assertTrue(shape["evidence"].endswith("; its rules match CREATE clusterroles, UPDATE clusterroles"), shape["evidence"])
        on_roles = copy.deepcopy(config)
        on_roles["webhooks"][0].pop("namespaceSelector")
        on_roles["webhooks"][0]["rules"] = [{"apiGroups": ["rbac.authorization.k8s.io"], "apiVersions": ["v1"], "resources": ["roles"], "operations": ["CREATE"]}]
        [shape] = ur.webhook_shapes([on_roles], READS["seeded-a"]["endpointslices"])
        self.assertEqual(shape["confidence"], ur.HIGH)
        self.assertTrue(shape["evidence"].endswith("no namespaceSelector; Service apps/gate has no ready endpoint; its rules match CREATE roles in kube-system,kube-public"), shape["evidence"])
        for selector, tail in (
            ({"matchExpressions": [{"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["kyverno"]}]}, "; its rules match CREATE roles in kube-system,kube-public"),
            ({"matchLabels": {"team": "a"}}, "; its rules match no write a node upgrade makes"),
        ):
            with self.subTest(selector=selector):
                on_roles["webhooks"][0]["namespaceSelector"] = selector
                [shape] = ur.webhook_shapes([on_roles], READS["seeded-a"]["endpointslices"])
                self.assertEqual(shape["confidence"], ur.MEDIUM)
                self.assertTrue(shape["evidence"].endswith(tail), shape["evidence"])
        # A fail-closed hook reaching pods whose Service has a ready endpoint (gmp-operator's): no shape.
        backed = copy.deepcopy(config)
        backed["webhooks"][0]["clientConfig"]["service"] = {"namespace": "gmp-system", "name": "gmp-operator"}
        self.assertEqual(ur.webhook_shapes([backed], READS["seeded-a"]["endpointslices"]), [])
        # The captured fail-closed hooks call gmp-operator, which has a ready endpoint, or a URL: no shape.
        self.assertEqual(ur.webhook_shapes(READS["seeded-a"]["webhooks"], READS["seeded-a"]["endpointslices"]), [])
        # Without the endpoint read the check cannot run.
        self.assertEqual(ur.webhook_shapes([config], None), [])
        # Rules decide the confidence: rules that match no blocking write are the
        # lesser shape whatever the timeout and selector, and a hook with no rules matches nothing.
        gate = copy.deepcopy(config)
        gate["webhooks"][0].pop("namespaceSelector")
        gate["webhooks"][0]["rules"] = [{"apiGroups": [""], "apiVersions": ["v1"], "resources": ["configmaps"], "operations": ["CREATE"]}]
        [shape] = ur.webhook_shapes([gate], READS["seeded-a"]["endpointslices"])
        self.assertEqual((shape["entry"], shape["confidence"]), (7, ur.MEDIUM))
        self.assertTrue(shape["evidence"].endswith("timeout 30s, no namespaceSelector; Service apps/gate has no ready endpoint; its rules match no write a node upgrade makes"), shape["evidence"])
        gate["webhooks"][0].pop("rules")
        self.assertEqual(ur.webhook_shapes([gate], READS["seeded-a"]["endpointslices"]), [])
        gate["webhooks"][0]["rules"] = [{"apiGroups": ["*"], "apiVersions": ["*"], "resources": ["*"], "operations": ["*"]}]
        [shape] = ur.webhook_shapes([gate], READS["seeded-a"]["endpointslices"])
        self.assertEqual(shape["confidence"], ur.HIGH)
        self.assertNotIn("its rules match no write", shape["evidence"])
        self.assertTrue(all(w.get("rules") for i in READS["seeded-a"]["webhooks"] for w in i["webhooks"]), "the fixture carries the real rules")
        # The node upgrade's path is the readiness report's `UPGRADE_PATH_TARGETS`, pod creation one write of it: a
        # hook on the eviction, the node's registration, its lease, or a replacement pod's
        # binding or token stops the upgrade by itself, and is the full shape on that rule.
        for group, resource, operation in (("", "pods/eviction", "CREATE"), ("", "nodes", "CREATE"), ("coordination.k8s.io", "leases", "UPDATE"), ("", "pods/binding", "CREATE"), ("", "serviceaccounts/token", "CREATE")):
            with self.subTest(resource=resource):
                path_gate = copy.deepcopy(gate)
                path_gate["webhooks"][0]["rules"] = [{"apiGroups": [group], "apiVersions": ["v1"], "resources": [resource], "operations": [operation]}]
                [shape] = ur.webhook_shapes([path_gate], READS["seeded-a"]["endpointslices"])
                self.assertEqual(shape["confidence"], ur.HIGH)
                self.assertTrue(shape["evidence"].endswith(f"; its rules match {operation} {resource}"), shape["evidence"])
        # Among lesser hooks, one with a blocking write still files before one without: pod creation
        # behind a namespaceSelector beats a configmaps write listed first.
        configmaps_first = copy.deepcopy(gate["webhooks"][0])
        configmaps_first["name"] = "configmaps.example.io"
        configmaps_first["rules"] = [{"apiGroups": [""], "apiVersions": ["v1"], "resources": ["configmaps"], "operations": ["CREATE"]}]
        pods_behind_selector = {**copy.deepcopy(configmaps_first), "name": "pods.example.io", "namespaceSelector": {"matchLabels": {"team": "a"}}}
        pods_behind_selector["rules"] = [{"apiGroups": [""], "apiVersions": ["v1"], "resources": ["pods"], "operations": ["CREATE"]}]
        lesser = {"kind": "ValidatingWebhookConfiguration", "metadata": {"name": "lesser"}, "webhooks": [configmaps_first, pods_behind_selector]}
        [shape] = ur.webhook_shapes([lesser], READS["seeded-a"]["endpointslices"])
        self.assertEqual((shape["confidence"], shape["detail"]), (ur.MEDIUM, "webhook pods.example.io"))
        self.assertTrue(shape["evidence"].endswith("; its rules match CREATE pods"), shape["evidence"])
        # One shape per configuration, on a hook with a blocking write when one qualifies,
        # whatever the hook order.
        on_pods = copy.deepcopy(gate["webhooks"][0])
        on_pods["name"] = "pods.example.io"
        off_pods = copy.deepcopy(on_pods)
        off_pods["name"] = "configmaps.example.io"
        off_pods["rules"] = [{"apiGroups": [""], "apiVersions": ["v1"], "resources": ["configmaps"], "operations": ["CREATE"]}]
        two = {"kind": "MutatingWebhookConfiguration", "metadata": {"name": "two"}, "webhooks": [off_pods, on_pods]}
        [shape] = ur.webhook_shapes([two], READS["seeded-a"]["endpointslices"])
        self.assertEqual((shape["object"], shape["confidence"], shape["detail"]), ("MutatingWebhookConfiguration/two", ur.HIGH, "webhook pods.example.io"))
        # The most severe hook decides, not the first with a blocking write: a lesser such hook (a
        # lease write, or pod creation, behind a namespaceSelector) listed before a full-shape
        # pod-creation hook leaves the configuration high on the full-shape hook.
        on_pod_create = {**copy.deepcopy(on_pods), "rules": pod_rule}
        lesser_lease = {**copy.deepcopy(on_pods), "name": "leases.example.io", "namespaceSelector": {"matchLabels": {"team": "a"}}, "rules": [{"apiGroups": ["coordination.k8s.io"], "apiVersions": ["v1"], "resources": ["leases"], "operations": ["UPDATE"]}]}
        lesser_pods = {**copy.deepcopy(on_pods), "name": "team-a-pods.example.io", "namespaceSelector": {"matchLabels": {"team": "a"}}, "rules": pod_rule}
        for first in (lesser_lease, lesser_pods):
            with self.subTest(first=first["name"]):
                [shape] = ur.webhook_shapes([{**two, "webhooks": [first, on_pod_create]}], READS["seeded-a"]["endpointslices"])
                self.assertEqual((shape["confidence"], shape["detail"]), (ur.HIGH, "webhook pods.example.io"))
                self.assertIn("timeout 30s, no namespaceSelector;", shape["evidence"])
        # Among hooks of equal rank, the first in the configuration is filed.
        [shape] = ur.webhook_shapes([{**two, "webhooks": [lesser_lease, lesser_pods]}], READS["seeded-a"]["endpointslices"])
        self.assertEqual((shape["confidence"], shape["detail"]), (ur.MEDIUM, "webhook leases.example.io"))
        # A hook with no blocking write that calls a Service with a ready endpoint: no shape.
        off_pods["clientConfig"]["service"] = {"namespace": "gmp-system", "name": "gmp-operator"}
        self.assertEqual(ur.webhook_shapes([{**two, "webhooks": [off_pods]}], READS["seeded-a"]["endpointslices"]), [])
        # GKE's own add-on configurations are filed for a blocking write alone. The captured
        # gmp-operator ones (label addonmanager.kubernetes.io/mode) gate monitoring resources:
        # with no ready endpoint behind gmp-operator they are still no shape, and the same
        # configuration without the label, or GKE's component annotation, is the lesser shape.
        for cluster in ("seeded-a", "gemma-gpu-upgraded"):
            self.assertEqual(ur.webhook_shapes(READS[cluster]["webhooks"], []), [], cluster)
        [gmp] = [c for c in READS["gemma-gpu-upgraded"]["webhooks"] if c["kind"] == "MutatingWebhookConfiguration" and c["metadata"]["name"].startswith("gmp-operator.")]
        owned = copy.deepcopy(gmp)
        owned["metadata"]["labels"] = {}
        [shape] = ur.webhook_shapes([owned], [])
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        self.assertTrue(shape["evidence"].endswith("Service gmp-system/gmp-operator has no ready endpoint; its rules match no write a node upgrade makes"), shape["evidence"])
        annotated = copy.deepcopy(owned)
        annotated["metadata"]["annotations"] = {"components.gke.io/component-name": "gmp-operator"}
        self.assertEqual(ur.webhook_shapes([annotated], []), [])
        # On the path an add-on's hook stops the upgrade whoever owns it, and is filed.
        gmp_on_path = copy.deepcopy(gmp)
        gmp_on_path["webhooks"][0]["rules"] = pod_rule
        [shape] = ur.webhook_shapes([gmp_on_path], [])
        self.assertEqual((shape["object"], shape["confidence"]), ("MutatingWebhookConfiguration/gmp-operator.gmp-system.monitoring.googleapis.com", ur.HIGH))

    def test_entry_7_system_crd_writes_are_on_the_path_on_gke_1_35(self):
        # On a control plane at GKE 1.35 or later the readiness report grades a dead hook on a system
        # CRD write as blocking, outside a GKE add-on's own configuration; below 1.35, with no target
        # read, it does not. The shape follows it. A CRD write is cluster-scoped, so the selector
        # exempts nothing there.
        slices = READS["seeded-a"]["endpointslices"]
        crd_rule = [{"apiGroups": ["apiextensions.k8s.io"], "apiVersions": ["v1"], "resources": ["customresourcedefinitions"], "operations": ["CREATE", "UPDATE"], "scope": "Cluster"}]
        hook = {"name": "crd.example.io", "failurePolicy": "Fail", "timeoutSeconds": 30, "rules": crd_rule, "namespaceSelector": {"matchExpressions": [{"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["kube-system"]}]}, "clientConfig": {"service": {"namespace": "apps", "name": "gate"}}}
        config = {"kind": "ValidatingWebhookConfiguration", "metadata": {"name": "crd"}, "webhooks": [hook]}
        [shape] = ur.webhook_shapes([config], slices, "1.35.8-gke.1975000")
        self.assertEqual(shape["confidence"], ur.HIGH)
        self.assertTrue(shape["evidence"].endswith("; its rules match CREATE customresourcedefinitions in apiextensions.k8s.io, UPDATE customresourcedefinitions in apiextensions.k8s.io"), shape["evidence"])
        for control_plane in ("1.34.1-gke.1829001", ""):
            with self.subTest(control_plane=control_plane):
                [shape] = ur.webhook_shapes([config], slices, control_plane)
                self.assertEqual(shape["confidence"], ur.MEDIUM)
                self.assertTrue(shape["evidence"].endswith(ur.WEBHOOK_OFF_PATH_EVIDENCE), shape["evidence"])
        # A system CRD rule that can match cluster-scoped writes (scope Cluster, "*", or none) is
        # one no selector exempts; the same rule on namespaced writes alone, behind a selector that
        # admits kube-system, is a blocking write the selector is read as exempting.
        admits_kube_system = {"matchExpressions": [{"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["kyverno"]}]}
        for scope, confidence in (("Cluster", ur.HIGH), ("*", ur.HIGH), (None, ur.HIGH), ("Namespaced", ur.MEDIUM)):
            with self.subTest(scope=scope):
                gke_rule = {"apiGroups": ["networking.gke.io"], "apiVersions": ["*"], "resources": ["*"], "operations": ["CREATE"], "scope": scope}
                if scope is None:
                    gke_rule.pop("scope")
                gke = {**copy.deepcopy(hook), "namespaceSelector": admits_kube_system, "rules": [gke_rule]}
                [shape] = ur.webhook_shapes([{**config, "webhooks": [gke]}], slices, "1.35.8-gke.1975000")
                self.assertEqual(shape["confidence"], confidence)
                self.assertTrue(shape["evidence"].endswith("; its rules match CREATE * in networking.gke.io"), shape["evidence"])
        # Behind a selector that leaves out kube-system the readiness matcher drops a rule whose
        # scope is "*" or none; its cluster-scoped writes are still blocking, so all three file high.
        for scope in ("Cluster", "*", None):
            with self.subTest(scope=scope, selector="excludes kube-system"):
                gke_rule = {"apiGroups": ["networking.gke.io"], "apiVersions": ["*"], "resources": ["*"], "operations": ["CREATE"], "scope": scope}
                if scope is None:
                    gke_rule.pop("scope")
                [shape] = ur.webhook_shapes([{**config, "webhooks": [{**copy.deepcopy(hook), "rules": [gke_rule]}]}], slices, "1.35.8-gke.1975000")
                self.assertEqual(shape["confidence"], ur.HIGH)
                self.assertTrue(shape["evidence"].endswith("; its rules match CREATE * in networking.gke.io"), shape["evidence"])
        # A rule with scope "*" or none that names only a namespaced kind reaches no cluster-scoped
        # write, so the selector exempts it as before: the matcher can't tell a gke.io kind's scope.
        for scope in ("*", None):
            with self.subTest(scope=scope, resource="managedcertificates"):
                gke_rule = {"apiGroups": ["networking.gke.io"], "apiVersions": ["*"], "resources": ["managedcertificates"], "operations": ["CREATE"], "scope": scope}
                if scope is None:
                    gke_rule.pop("scope")
                [shape] = ur.webhook_shapes([{**config, "webhooks": [{**copy.deepcopy(hook), "rules": [gke_rule]}]}], slices, "1.35.8-gke.1975000")
                self.assertEqual(shape["confidence"], ur.MEDIUM)
        # A CRD write is cluster-scoped whatever scope the rule names: a rule with scope "*", or with
        # none, matches it too, and the selector exempts nothing there.
        for scope in ("*", None):
            with self.subTest(crd_scope=scope):
                rule = {**crd_rule[0], "operations": ["CREATE"]}
                if scope is None:
                    rule.pop("scope")
                else:
                    rule["scope"] = scope
                [shape] = ur.webhook_shapes([{**config, "webhooks": [{**copy.deepcopy(hook), "rules": [rule]}]}], slices, "1.35.8-gke.1975000")
                self.assertEqual(shape["confidence"], ur.HIGH)
        # The seeded crd gate's shape: capacitybuffers, no selector, a 2-second timeout. On the path
        # at 1.35, and the lesser shape for its timeout.
        buffers = {**copy.deepcopy(hook), "timeoutSeconds": 2, "rules": [{"apiGroups": ["autoscaling.x-k8s.io"], "apiVersions": ["*"], "resources": ["capacitybuffers"], "operations": ["CREATE", "UPDATE"], "scope": "Namespaced"}]}
        buffers.pop("namespaceSelector")
        [shape] = ur.webhook_shapes([{**config, "webhooks": [buffers]}], slices, "1.35.10-gke.1122000")
        self.assertEqual(shape["confidence"], ur.MEDIUM)
        self.assertTrue(shape["evidence"].endswith("timeout 2s, no namespaceSelector; Service apps/gate has no ready endpoint; its rules match CREATE capacitybuffers in autoscaling.x-k8s.io, UPDATE capacitybuffers in autoscaling.x-k8s.io"), shape["evidence"])
        # A GKE add-on's own configuration is not graded on the system CRD writes, as the readiness
        # report leaves them out for one, so off the rest of the path it is no shape.
        addon = {**config, "metadata": {"name": "crd", "labels": {"addonmanager.kubernetes.io/mode": "Reconcile"}}}
        self.assertEqual(ur.webhook_shapes([addon], slices, "1.35.8-gke.1975000"), [])
        # `collect_shapes` passes the cluster's control-plane version.
        reads = {**READS["seeded-a"], "webhooks": [config]}
        for control_plane, confidence in (("1.35.8-gke.1975000", ur.HIGH), ("1.34.1-gke.1829001", ur.MEDIUM)):
            with self.subTest(through="collect_shapes", control_plane=control_plane):
                [shape] = [s for s in ur.collect_shapes({**cluster_doc("seeded-a"), "currentMasterVersion": control_plane}, reads) if s["entry"] == 7]
                self.assertEqual(shape["confidence"], confidence)

    def test_entry_7_evidence_names_whole_writes_within_the_excerpt(self):
        # A wide rule matches more writes than the excerpt holds: the evidence keeps whole labels in
        # the path's order and counts the rest, where `_shape` would otherwise cut a label mid-word.
        from collect import _upgrade_readiness  # noqa: PLC0415 -- the loader the shape uses

        readiness = _upgrade_readiness()
        hook = {"name": "policy.example.io", "failurePolicy": "Fail", "timeoutSeconds": 30, "rules": [{"apiGroups": ["*"], "apiVersions": ["*"], "resources": ["*", "*/*"], "operations": ["*"], "scope": "*"}], "clientConfig": {"service": {"namespace": "policy", "name": "engine"}}}
        written = readiness.upgrade_path_matches(hook) + readiness.kube_system_write_matches(hook) + readiness.system_crd_write_matches(hook)
        [shape] = ur.webhook_shapes([{"kind": "ValidatingWebhookConfiguration", "metadata": {"name": "policy"}, "webhooks": [hook]}], READS["seeded-a"]["endpointslices"], "1.35.8-gke.1975000")
        self.assertEqual(shape["confidence"], ur.HIGH)
        self.assertLessEqual(len(shape["evidence"]), ur.MESSAGE_EXCERPT_CHARS)
        match = re.search(r"; its rules match (.+) and (\d+) more$", shape["evidence"])
        self.assertIsNotNone(match, shape["evidence"])
        shown = match.group(1).split(readiness.LIST_SEPARATOR)
        self.assertEqual(shown, written[: len(shown)])
        self.assertEqual(len(shown) + int(match.group(2)), len(written))
        self.assertEqual((ur._named_writes(["CREATE pods"], 40, ", "), ur._named_writes(["CREATE pods", "CREATE nodes"], 22, ", "), ur._named_writes(["CREATE pods"], 5, ", ")), ("CREATE pods", "CREATE pods and 1 more", "1 write(s) an upgrade makes"))

    def test_entry_7_planted_fail_closed_gate_is_a_medium_risk(self):
        # Its guard is the line upgrades-retrospective-failclosed-webhook reads.
        reads = {**READS["seeded-a"], "webhooks": READS["seeded-a"]["webhooks"] + [PLANTED_FAIL_CLOSED_GATE]}
        [shape] = [s for s in ur.collect_shapes(cluster_doc("seeded-a"), reads) if s["entry"] == 7]
        self.assertEqual((shape["object"], shape["confidence"]), ("ValidatingWebhookConfiguration/seeded-fail-closed-gate", ur.MEDIUM))
        self.assertEqual(shape["evidence"], "webhook gate.seeded.invalid failurePolicy Fail, timeout 30s; Service seeded-upgrade/nonexistent-admission-gate has no ready endpoint; its rules match no write a node upgrade makes")
        [guard] = ur.risk_guards_for(SEEDED, [shape], "2026-10-08T18:00:00Z")
        self.assertEqual((guard["kind"], f"{guard['cluster']}/{guard['object']}: entry {guard['entry']}"), (ur.GUARD_KIND_RISK, f"{SEEDED}/ValidatingWebhookConfiguration/seeded-fail-closed-gate: entry 7"))

    def test_shapes_from_a_bare_pod_and_affinity_and_local_ssd(self):
        bare = pod("edge", images=["gcr.io/google-containers/pause:3.2"])
        bare["spec"]["affinity"] = {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{"matchExpressions": [{"key": "failure-domain.beta.kubernetes.io/zone", "operator": "In", "values": ["us-central1-a"]}]}]}}}
        bare["spec"]["volumes"] = [{"name": "scratch", "hostPath": {"path": "/mnt/disks/ssd0"}}]
        shapes = ur.collect_shapes(cluster_doc("seeded-a"), {"pods": [bare], "owners": [], "workloads": [], "pdbs": [], "storage": [], "webhooks": [], "endpointslices": []})
        self.assertEqual([(s["object"], s["entry"]) for s in shapes], [("apps/Pod/edge", 4), ("apps/Pod/edge", 12), ("apps/Pod/edge", 20)])
        self.assertEqual(next(s for s in shapes if s["entry"] == 12)["evidence"], "selector affinity on failure-domain.beta.kubernetes.io/zone")

    def test_stateful_volume_names_are_anchored(self):
        for name, expected in (("queue", True), ("alertmanager-data", True), ("nginx-cache", False), ("cache", False), ("wallet", False), ("pg-wal", True), ("dbx", False), ("db", True), ("swaldo", False)):
            with self.subTest(name=name):
                self.assertEqual(bool(ur.STATEFUL_VOLUME_NAME_RE.search(name)), expected)

    def test_gpu_without_a_cuda_pin_is_not_a_shape(self):
        plain = pod("gpu-job")
        plain["spec"]["containers"][0]["resources"] = {"limits": {"nvidia.com/gpu": "1"}}
        self.assertEqual(ur.shapes_in_spec(ur._object_of("apps", "Pod", "gpu-job"), plain["spec"]), [])
        plain["spec"]["containers"][0]["env"] = [{"name": "CUDA_VERSION", "value": "12.2"}]
        [shape] = ur.shapes_in_spec(ur._object_of("apps", "Pod", "gpu-job"), plain["spec"])
        self.assertEqual(shape["evidence"], "nvidia.com/gpu requested with env CUDA_VERSION=12.2")

    def test_risk_guards_carry_the_risk_kind(self):
        guards = ur.risk_guards_for(SEEDED, self.shapes, "2026-10-08T18:00:00Z")
        self.assertEqual(len(guards), 9)
        self.assertTrue(all(g["reads"] for g in guards))
        self.assertIn("nodes", next(g for g in guards if g["entry"] == 14)["reads"])
        self.assertTrue(all(g["kind"] == ur.GUARD_KIND_RISK and g["id"].startswith(f"{SEEDED}#risk#") for g in guards))
        failure = ur.guards_for(SEEDED, symptoms_of("seeded-a"), "2026-10-08T18:00:00Z")
        self.assertTrue(all(g["kind"] == ur.GUARD_KIND_FAILURE for g in failure))
        # The same object and entry can be both: the budget broke the last upgrade and is still there.
        ids = {g["id"] for g in guards} | {g["id"] for g in failure}
        self.assertIn(ur.guard_id(SEEDED, 1, "seeded-capacity/PodDisruptionBudget/inference-server", ur.GUARD_KIND_RISK), ids)
        self.assertIn(ur.guard_id(SEEDED, 1, "seeded-capacity/PodDisruptionBudget/inference-server", ur.GUARD_KIND_FAILURE), ids)


class NextUpgradeTest(unittest.TestCase):
    def test_daily_window_and_channel_target(self):
        nu = ur.next_upgrade(cluster_doc("seeded-a"), SERVER_CONFIG, NOW)
        self.assertEqual((nu["channel"], nu["target"], nu["current"], nu["below_target"]), ("REGULAR", "1.35.8-gke.1225000", "1.35.8-gke.1380001", False))
        self.assertEqual((nu["window"], nu["next_opens"], nu["exclusions"]), ("daily at 03:00 UTC for 4h", "2026-10-09T03:00:00Z", []))

    def test_recurring_window_and_active_exclusion(self):
        nu = ur.next_upgrade(cluster_doc("gemma-gpu-upgraded"), SERVER_CONFIG, NOW)
        self.assertEqual((nu["channel"], nu["target"], nu["below_target"]), ("EXTENDED", "1.36.4-gke.1247000", True))
        self.assertTrue(nu["window"].startswith("DAILY at"))
        self.assertGreater(nu["next_opens"], "2026-10-08T18:00:00Z")
        self.assertEqual(nu["exclusions"], [{"name": "hold-gpu-minor", "scope": "NO_MINOR_UPGRADES", "start": "2026-09-24T17:41:17Z", "end": "2026-10-21T00:00:00Z", "active": True}])

    def test_weekly_rule_no_channel_and_no_window(self):
        cluster = cluster_doc("seeded-a")
        cluster["releaseChannel"] = {}
        cluster["maintenancePolicy"] = {"window": {"recurringWindow": {"recurrence": "FREQ=WEEKLY;BYDAY=SA,SU", "window": {"startTime": "2024-01-06T09:00:00Z", "endTime": "2024-01-06T17:00:00Z"}}}}
        nu = ur.next_upgrade(cluster, SERVER_CONFIG, NOW)  # NOW is a Thursday
        self.assertEqual(nu["target"], SERVER_CONFIG["defaultClusterVersion"])
        self.assertEqual((nu["window"], nu["next_opens"]), ("WEEKLY on SA,SU at 09:00 UTC for 8h", "2026-10-10T09:00:00Z"))
        # RFC 5545: WEEKLY without BYDAY repeats on DTSTART's weekday (a Saturday), not daily.
        cluster["maintenancePolicy"]["window"]["recurringWindow"]["recurrence"] = "FREQ=WEEKLY"
        nu = ur.next_upgrade(cluster, SERVER_CONFIG, NOW)
        self.assertEqual(nu["next_opens"], "2026-10-10T09:00:00Z")
        cluster["maintenancePolicy"] = {}
        nu = ur.next_upgrade(cluster, None, NOW)
        self.assertEqual((nu["target"], nu["below_target"], nu["window"], nu["next_opens"]), (None, None, ur.NO_WINDOW_TEXT, None))

    def test_daily_with_byday_opens_and_closes_on_the_named_days_in_both_parsers(self):
        # RFC 5545 lets FREQ=DAILY carry BYDAY, and one parse serves the next opening and the last
        # closing: a Monday-to-Friday 03:00-07:00Z window read on a Friday evening next opens on the
        # Monday, and last closed that Friday at 07:00Z, in both.
        window = {"recurringWindow": {"recurrence": "FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR", "window": {"startTime": "2026-01-05T03:00:00Z", "endTime": "2026-01-05T07:00:00Z"}}}
        friday_evening = datetime(2026, 10, 9, 20, 0, tzinfo=timezone.utc)
        text, opens = ur._next_opening(window, friday_evening)
        self.assertEqual((text, opens), ("DAILY on MO,TU,WE,TH,FR at 03:00 UTC for 4h", datetime(2026, 10, 12, 3, 0, tzinfo=timezone.utc)))
        self.assertEqual(ur._last_closing(window, friday_evening), (False, datetime(2026, 10, 9, 7, 0, tzinfo=timezone.utc)))
        rule, freq, start, length, days = ur.recurring_window_rule(window["recurringWindow"])
        self.assertEqual((rule["FREQ"], freq, length, days), ("DAILY", ur.RRULE_FREQ_DAILY, timedelta(hours=4), [0, 1, 2, 3, 4]))

    def test_server_config_is_fetched_once_per_location(self):
        fleet = FakeFleet()
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: home, ur.STORE_HOME_ENV: home}), redirect_stderr(io.StringIO()):
            ur.collect(args(), run=fleet, now=NOW)
        self.assertEqual(sum(1 for c in fleet.calls if "get-server-config" in c), 1)


# Another process holding the lock: it takes the flock, says so, and releases it on a line of stdin.
HOLD_LOCK_SCRIPT = """
import fcntl, os, sys
path = sys.argv[1]
os.makedirs(os.path.dirname(path), exist_ok=True)
fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.readline()
fcntl.flock(fd, fcntl.LOCK_UN)
"""


class MemoryRecordStore:
    """The audit-report store's state and report records (#5619), in memory, written once as the listener does."""

    def __init__(self):
        self.records: dict[tuple[str, str, str], bytes] = {}
        self.writer: str | None = None
        self.ring: dict[str, str] = {}
        self.refuse_writes: Exception | None = None
        self.refuse_reads: Exception | None = None

    def latest_writer(self, audit_id, repo):
        if self.refuse_reads:
            raise self.refuse_reads
        return self.writer

    def list_runs(self, audit_id, repo):
        # The ring as the broker lists it: one entry per finished run, its writer beside it.
        return [f"{stamp}.json" for stamp in sorted(self.ring)]

    def run_writer(self, audit_id, repo, name):
        return self.ring.get(name[: -len(".json")])

    def read_run_record(self, prefix, audit_id, repo, run):
        if self.refuse_reads:
            raise self.refuse_reads
        return self.records.get((prefix, audit_id, run))

    def write_run_record(self, prefix, audit_id, repo, run, data):
        if self.refuse_writes:
            raise self.refuse_writes
        key = (prefix, audit_id, run)
        if key in self.records and self.records[key] != data:
            raise report_status.ReportStoreError("written already", 409)
        self.records[key] = data

    def record(self, prefix, run, stream=ur.AUDIT_ID) -> dict:
        return json.loads(self.records[(prefix, stream, run)])


class BrokerStateTest(unittest.TestCase):
    """Profile work (#5619): the state and report live in the audit-report store, and no file is written."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.store = MemoryRecordStore()
        self.run_id = "task-1"

    def state(self, run=None):
        return ur.BrokerState(self.store, ur.AUDIT_ID, "acme/fleet", run or self.run_id, True)

    def collect(self, fleet=None, now=NOW, **overrides):
        with mock.patch.object(ur, "broker_state", return_value=self.state()), redirect_stderr(io.StringIO()):
            return ur.collect(args(**overrides), run=fleet or FakeFleet(), now=now, session=FakeSession())

    def finished(self, run):
        # `finish` wrote the run's ring entry, and the broker stamped it and latest with its task.
        self.store.writer = f"builtin-schedule:{ur.AUDIT_ID}:{run}"
        self.store.ring[f"20261008T18{len(self.store.ring):04d}.000000Z"] = self.store.writer

    def test_a_full_run_saves_its_state_and_report_as_records_and_writes_no_file(self):
        result = self.collect(manifest_file=str(self.home / "manifest.json"))
        self.assertTrue(result["baseline_saved"])
        state = self.store.record(report_status.STATE_RECORD_PREFIX, "task-1")
        self.assertEqual((ur.STATE_RECORD_VERSION, "task-1"), (state["version"], state["run_id"]))
        self.assertEqual(ur.LEDGER_VERSION, state["ledger"]["version"])
        self.assertIn(SEEDED, state["ledger"]["clusters"])
        self.assertEqual(ur.GUARDS_VERSION, state["guards"]["version"])
        report = self.store.record(report_status.REPORT_RECORD_PREFIX, "task-1")
        self.assertEqual(result["report"], report["markdown"])
        self.assertEqual([GEMMA, SEEDED], [r["cluster"] for r in report["index"]["reviews"]])
        self.assertEqual({"cluster", "gate"}, set(report["index"]["reviews"][0]))
        self.assertNotIn("what_failed", json.dumps(report["index"]))
        # No state or report file on a volume the Job pod doesn't have (the
        # per-run kubeconfigs are scratch, not state), and no limitation.
        self.assertEqual(["manifest.json"], sorted(p.name for p in self.home.iterdir() if not p.name.startswith(".")))
        self.assertNotIn("baseline not saved", json.dumps(result["manifest"]))

    def test_the_next_run_starts_from_the_finished_runs_state(self):
        self.collect()
        self.finished("task-1")
        self.run_id = "task-2"
        second = self.collect()
        self.assertEqual([], second["reviews"])
        self.assertEqual([GEMMA, SEEDED], [u["cluster"] for u in second["unchanged"]])

    def test_a_run_that_died_before_finish_does_not_move_the_baseline(self):
        self.collect()
        self.finished("task-1")
        self.run_id = "task-2"
        later = datetime(2026, 10, 9, 18, 0, tzinfo=timezone.utc)
        self.collect(FakeFleet(broken=["gemma-gpu-upgraded"]), now=later)
        # task-2 saved its state, but latest is still task-1's: task-3 reads task-1's.
        self.run_id = "task-3"
        with mock.patch.object(ur, "load_broker_state", wraps=ur.load_broker_state) as load:
            self.collect(now=later)
        current = report_status.current_run_record(self.store, report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "acme/fleet")
        self.assertEqual("task-1", current[0])
        load.assert_called_once()

    def test_a_first_profile_run_starts_from_the_seed(self):
        seed_ledger = {**ur.empty_ledger(), "clusters": {"p/l/seeded-only": {"control_plane": "1.30.0", "last_run": "2026-10-01T00:00:00Z"}}}
        self.store.records[(report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "seed")] = ur._record_bytes(
            {"version": ur.STATE_RECORD_VERSION, "run_id": "seed", "ledger": seed_ledger, "guards": ur.empty_guards()}
        )
        ledger, guards = ur.load_broker_state(self.state())
        self.assertEqual(seed_ledger, ledger)
        self.assertEqual(ur.empty_guards(), guards)

    def test_a_scoped_run_writes_no_record(self):
        result = self.collect(cluster=[SEEDED])
        self.assertTrue(result["scoped"])
        self.assertEqual({}, self.store.records)
        self.assertNotIn("baseline_saved", result)

    def test_a_dry_run_writes_no_record(self):
        self.collect(dry_run=True)
        self.assertEqual({}, self.store.records)

    def test_a_refused_or_oversized_record_is_a_limitation_never_a_clean_run(self):
        for name, refuse, cap in (
            ("an older broker", report_status.ReportStoreUnavailable("HTTP 404 not_found", 404), None),
            ("an older listener", report_status.ReportStoreError("HTTP 400 no such run", 400), None),
            ("over the cap", None, 64),
        ):
            with self.subTest(name):
                self.store = MemoryRecordStore()
                self.store.refuse_writes = refuse
                with mock.patch.object(report_status, "STATE_MAX_BYTES", cap or report_status.STATE_MAX_BYTES):
                    result = self.collect(manifest_file=str(self.home / "manifest.json"))
                self.assertFalse(result["baseline_saved"])
                self.assertTrue(result["manifest"]["partial"])
                self.assertIn(ur.BASELINE_NOT_SAVED_TEXT.format(error="")[:-1], result["manifest"]["limitations"])
                self.assertEqual({}, self.store.records)
                # What `finish` reads: the drafted document's coverage gaps, so the run is partial.
                document = audit_report.draft_findings(result["manifest"], ur.AUDIT_ID)
                gaps = audit_report.coverage_gaps(document)
                self.assertTrue(any(ur.BASELINE_NOT_SAVED_TARGET in gap and "baseline not saved" in gap for gap in gaps), gaps)

    def test_a_run_with_no_task_id_saves_nothing_and_says_so(self):
        self.run_id = ""
        with mock.patch.object(ur, "broker_state", return_value=ur.BrokerState(self.store, ur.AUDIT_ID, "acme/fleet", None, True)), \
                redirect_stderr(io.StringIO()):
            result = ur.collect(args(manifest_file=str(self.home / "m.json")), run=FakeFleet(), now=NOW, session=FakeSession())
        self.assertIn("no task id", result["manifest"]["limitations"])
        self.assertEqual({}, self.store.records)

    def test_an_unreadable_store_or_record_stops_the_run_with_nothing_written(self):
        self.store.refuse_reads = report_status.ReportStoreUnavailable("HTTP 503", 503)
        with self.assertRaises(ur.StateUnreadable):
            self.collect()
        self.store = MemoryRecordStore()
        self.finished("task-0")
        for name, body in (
            ("not JSON", b"{"),
            ("another record version", ur._record_bytes({"version": 99, "run_id": "task-0"})),
            ("no ledger", ur._record_bytes({"version": ur.STATE_RECORD_VERSION, "run_id": "task-0", "guards": ur.empty_guards()})),
            ("old guards", ur._record_bytes({"version": ur.STATE_RECORD_VERSION, "run_id": "task-0", "ledger": ur.empty_ledger(), "guards": {"version": 0}})),
        ):
            with self.subTest(name):
                self.store.records = {(report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "task-0"): body}
                with self.assertRaises(ur.StateUnreadable):
                    self.collect()
                self.assertEqual([(report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "task-0")], list(self.store.records))

    def test_a_run_that_writes_nothing_saves_no_record_and_reports_no_gap(self):
        # An on-demand run, or another audit's schedule: it reads and writes none.
        with mock.patch.object(ur, "broker_state", return_value=self.state()._replace(writes=False)), \
                redirect_stderr(io.StringIO()):
            result = ur.collect(args(manifest_file=str(self.home / "m.json")), run=FakeFleet(), now=NOW, session=FakeSession())
        self.assertEqual({}, self.store.records)
        self.assertNotIn("baseline_saved", result)
        self.assertNotIn("baseline not saved", json.dumps(result["manifest"]))

    def test_main_takes_no_lock_on_profile_work(self):
        with mock.patch.object(ur, "broker_state", return_value=self.state()), \
                mock.patch.object(ur, "acquire_lock") as lock, \
                mock.patch.object(ur, "discover_fleet", return_value=mock.Mock()), \
                mock.patch.object(ur, "exit_projects_text", return_value=""), \
                mock.patch.object(ur, "collect", return_value={"report": ""}):
            self.assertEqual(0, ur.main(["--full", "--scope-projects", PROJECT]))
        lock.assert_not_called()

    def canary(self):
        return ur.BrokerState(self.store, ur.AUDIT_ID + ur.CANARY_STREAM_SUFFIX, "acme/fleet", self.run_id, True)

    def main_with(self, state, argv, collect=None, merge=None, discover=None):
        err = io.StringIO()
        with mock.patch.object(ur, "broker_state", return_value=state), \
                mock.patch.object(ur, "discover_fleet", side_effect=discover or (lambda *a, **k: mock.Mock())), \
                mock.patch.object(ur, "exit_projects_text", return_value=""), \
                mock.patch.object(ur, "collect", side_effect=collect or AssertionError("the plain pass ran")), \
                mock.patch.object(ur, "merge_reviews", side_effect=merge or AssertionError("the merge ran")), \
                redirect_stderr(err), redirect_stdout(io.StringIO()) as out:
            code = ur.main(["--scope-projects", PROJECT, *argv])
        return code, out.getvalue(), err.getvalue()

    def test_the_canary_parents_plain_pass_is_refused_and_writes_nothing(self):
        # Its parent reaches no cluster: a plain pass would save an empty
        # state record, and the merge's own state would then be refused.
        for argv in (["--full"], ["--full", "--dry-run"], []):
            with self.subTest(argv=argv):
                code, out, err = self.main_with(self.canary(), argv)
                self.assertEqual(ur.EXIT_USAGE, code)
                self.assertIn(ur.CANARY_PLAIN_PASS_TEXT, err)
                self.assertEqual({}, self.store.records)

    def test_the_base_audits_plain_pass_still_saves_its_state(self):
        real, real_discover = ur.collect, ur.discover_fleet

        def real_collect(a, **k):
            return real(a, run=FakeFleet(), now=NOW, session=FakeSession())

        code, _, err = self.main_with(self.state(), ["--full"], collect=real_collect, discover=lambda *a, **k: real_discover(*a, **{**k, "run": FakeFleet()}))
        self.assertEqual(0, code, err)
        state = self.store.record(report_status.STATE_RECORD_PREFIX, self.run_id)
        self.assertIn(SEEDED, state["ledger"]["clusters"])

    def test_slices_and_the_merge_under_the_canary_are_not_refused(self):
        code, out, err = self.main_with(self.canary(), ["--full", "--slices", SEEDED])
        self.assertEqual(0, code, err)
        self.assertTrue(out.startswith(SEEDED + " " + ur.STATE_SLICE_PREFIX), out)
        result = self.home / "result.txt"
        result.write_text("no record\n")
        merged = []
        code, _, err = self.main_with(self.canary(), ["--full", "--merge-reviews", f"{SEEDED}={result}"], merge=lambda *a, **k: merged.append(1) or {"report": ""})
        self.assertEqual((0, [1]), (code, merged), err)

    def seed_files(self):
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, {**ur.empty_ledger(), "clusters": {SEEDED: {"control_plane": "1.35"}}})
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, ur.empty_guards())
        reports = self.home / ur.REPORTS_SUBDIR
        reports.mkdir()
        (reports / "20261122T180159Z.md").write_text("# report\n")
        ur.write_json_atomically(reports / "20261122T180159Z.json", {"generated_at": "2026-11-22T18:01:59Z", "reviews": [{"cluster": SEEDED, "gate": "clear", "what_failed": []}]})
        (reports / ur.LATEST_REPORT_LINK).symlink_to("20261122T180159Z.md")

    def export(self):
        with mock.patch.object(report_status, "BrokerReportStore", return_value=self.store), \
                mock.patch.object(ur, "_sibling_scripts"), \
                mock.patch.dict(sys.modules, {"audit_report": mock.Mock(shadow_store_repo=lambda audit: "acme/fleet")}):
            return ur.export_state(self.home)

    def test_no_seed_writes_both_records(self):
        self.seed_files()
        rc, line = self.export()
        self.assertEqual(0, rc, line)
        self.assertEqual(ur.EXPORT_DONE_TEXT.format(stream=ur.AUDIT_ID, run="seed"), line)
        state = self.store.record(report_status.STATE_RECORD_PREFIX, "seed")
        self.assertIn(SEEDED, state["ledger"]["clusters"])
        report = self.store.record(report_status.REPORT_RECORD_PREFIX, "seed")
        self.assertEqual("# report\n", report["markdown"])
        self.assertEqual([{"cluster": SEEDED, "gate": "clear"}], report["index"]["reviews"])
        self.assertEqual(2, len(self.store.records), "the export writes the two seed records and nothing else")

    def test_the_same_seed_is_left_as_it_is_and_says_so(self):
        self.seed_files()
        self.assertEqual(0, self.export()[0])
        before = dict(self.store.records)
        rc, line = self.export()
        self.assertEqual(0, rc)
        self.assertEqual(ur.EXPORT_ALREADY_TEXT.format(stream=ur.AUDIT_ID, kind="state and report", run="seed"), line)
        self.assertEqual(before, self.store.records)

    def test_a_half_finished_seed_is_completed_on_retry(self):
        self.seed_files()
        # A first export wrote state-seed and the store refused report-seed.
        state_key = (report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "seed")
        self.assertEqual(0, self.export()[0])
        state = self.store.records[state_key]
        self.store.records = {state_key: state}
        rc, line = self.export()
        self.assertEqual(0, rc, line)
        self.assertNotEqual(ur.EXPORT_ALREADY_TEXT.format(stream=ur.AUDIT_ID, kind="state and report", run="seed"), line)
        self.assertEqual(state, self.store.records[state_key])
        self.assertEqual("# report\n", self.store.record(report_status.REPORT_RECORD_PREFIX, "seed")["markdown"])

    def test_a_stored_seed_that_isnt_this_file_stores_is_named_and_nothing_written(self):
        # #10820: a seed is written once. A retry from files that moved on
        # since, or from another store, says so with both digests, nonzero,
        # and writes nothing, not even the half the store lacks.
        self.seed_files()
        state_key = (report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "seed")
        stored = b'{"run_id": "seed", "other": true}'
        self.store.records = {state_key: stored}
        rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertIn(f"state-seed sha256 {hashlib.sha256(stored).hexdigest()} stored", line)
        self.assertRegex(line, r"state-seed sha256 [0-9a-f]{64} stored, [0-9a-f]{64} here")
        self.assertNotIn("report-seed", line)
        self.assertTrue(line.startswith(f"{ur.AUDIT_ID}'s seed in the audit-report store isn't this file store's"))
        self.assertEqual({state_key: stored}, self.store.records)

    def test_a_stored_report_seed_that_isnt_this_file_stores_is_named_and_nothing_written(self):
        # The state seed matches and the report seed doesn't: the export
        # names the report record alone, exits nonzero and writes nothing.
        self.seed_files()
        self.assertEqual(0, self.export()[0])
        state_key = (report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "seed")
        report_key = (report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "seed")
        stored = b'{"run_id": "seed", "markdown": "# another report\\n"}'
        self.store.records[report_key] = stored
        before = dict(self.store.records)
        rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertTrue(line.startswith(f"{ur.AUDIT_ID}'s seed in the audit-report store isn't this file store's"))
        self.assertIn(f"report-seed sha256 {hashlib.sha256(stored).hexdigest()} stored", line)
        self.assertNotIn("state-seed", line)
        self.assertEqual(before, self.store.records)
        self.assertIn(state_key, self.store.records)

    def test_a_differing_report_seed_stops_the_state_seed_the_store_lacks_too(self):
        # Every stored seed is compared before anything is written: with no
        # state seed stored and a report seed that differs, the state seed is
        # not written first.
        self.seed_files()
        report_key = (report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "seed")
        stored = b'{"run_id": "seed", "markdown": "# another report\n"}'
        self.store.records = {report_key: stored}
        rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertIn(f"report-seed sha256 {hashlib.sha256(stored).hexdigest()} stored", line)
        self.assertEqual({report_key: stored}, self.store.records)

    def test_both_seeds_differing_are_both_named(self):
        self.seed_files()
        state_key = (report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "seed")
        report_key = (report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "seed")
        stored = {state_key: b'{"run_id": "seed", "other": true}', report_key: b'{"run_id": "seed", "markdown": "# another report\n"}'}
        self.store.records = dict(stored)
        rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertIn("state-seed sha256", line)
        self.assertIn("report-seed sha256", line)
        self.assertEqual(stored, self.store.records)

    def test_a_file_store_a_run_would_refuse_is_not_seeded(self):
        cases = (
            ("guards absent beside a ledger", lambda: (self.home / ur.GUARDS_FILENAME).unlink(), "absent beside"),
            ("a reset pending its baseline", lambda: (self.home / ur.RESET_MARKER_FILENAME).write_text("{}"), "reset is pending"),
            ("a crash record", lambda: ((self.home / ur.LEDGER_FILENAME).rename(self.home / (ur.LEDGER_FILENAME + ".unreadable-20261122T180159Z"))), "crash record"),
        )
        for name, damage, said in cases:
            with self.subTest(name):
                for path in list(self.home.iterdir()):
                    shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
                self.store = MemoryRecordStore()
                self.seed_files()
                damage()
                rc, line = self.export()
                self.assertEqual(ur.EXIT_USAGE, rc)
                self.assertIn(said, line)
                self.assertEqual({}, self.store.records)

    def test_a_stream_past_its_seed_says_so_and_writes_nothing(self):
        # The store refuses the seed once a scheduled run completed (#10820).
        self.seed_files()

        def superseded(*args):
            raise report_status.SeedSuperseded("refused", 409)

        with mock.patch.object(self.store, "read_run_record", superseded):
            rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertEqual(ur.EXPORT_SUPERSEDED_TEXT.format(stream=ur.AUDIT_ID), line)
        self.assertEqual({}, self.store.records)

    def test_a_run_holding_the_lock_holds_the_seed(self):
        self.seed_files()
        with mock.patch.object(ur, "acquire_lock", return_value=None):
            rc, line = self.export()
        self.assertEqual(1, rc)
        self.assertEqual({}, self.store.records)

    def test_export_takes_no_other_mode_flag(self):
        for extra in (["--dry-run"], ["--cluster", "not-a-cluster-path"], ["--probe-lock"], ["--ledger", "/x/ledger.json"],
                      ["--guards", "/x/guards.json"], ["--project", "p"], ["--scope-projects", PROJECT]):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.EXIT_USAGE, ur.main(["--export-state", *extra]))
                self.assertIn("no other mode flag", err.getvalue())

    def test_export_runs_bare_on_an_install_that_declares_a_scope(self):
        # The seed sweeps no fleet, so the declared scope's flags aren't asked for.
        # main sets the module's declared scope; put it back for the tests after.
        self.addCleanup(ur.declared_scope.set, None, None, None)
        with mock.patch.dict(os.environ, {"KUBEAGENTS_SCOPE_DECLARED": "true"}), \
                mock.patch.object(ur, "export_state", return_value=(0, "seeded")) as export, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, ur.main(["--export-state"]))
        export.assert_called_once()
        self.assertIn("seeded", out.getvalue())

    def test_a_planted_report_link_publishes_nothing_outside_the_store(self):
        self.seed_files()
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "secret.md").write_text("root-only text\n")
        link = self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK
        reports = self.home / ur.REPORTS_SUBDIR
        (reports / "20261122T180159Z-scoped.md").write_text("# scoped\n")
        for name, target in (
            ("an absolute path outside", str(outside / "secret.md")),
            ("a relative walk out", "../../" + str(outside / "secret.md")),
            ("a name that is not a report's", "notes.md"),
            ("a scoped report", "20261122T180159Z-scoped.md"),
        ):
            with self.subTest(name):
                self.store = MemoryRecordStore()
                link.unlink()
                link.symlink_to(target)
                rc, line = self.export()
                self.assertEqual(0, rc, line)
                report = self.store.record(report_status.REPORT_RECORD_PREFIX, "seed")
                self.assertEqual("", report["markdown"])
                self.assertNotIn("root-only", json.dumps(report))

    def test_a_state_file_link_is_not_followed(self):
        # The seed publishes what it reads, so a link at a state file's name is refused, never read.
        for name in (ur.LEDGER_FILENAME, ur.GUARDS_FILENAME):
            with self.subTest(name=name):
                for path in list(self.home.iterdir()):
                    shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
                self.store = MemoryRecordStore()
                self.seed_files()
                outside = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
                target = outside / name
                target.write_bytes((self.home / name).read_bytes())
                (self.home / name).unlink()
                (self.home / name).symlink_to(target)
                rc, line = self.export()
                self.assertEqual(ur.EXIT_USAGE, rc)
                self.assertEqual({}, self.store.records)

    def test_a_state_file_of_another_version_is_not_seeded(self):
        self.seed_files()
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, {"version": 99, "guards": []})
        rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertIn("version", line)
        self.assertEqual({}, self.store.records)

    def test_a_symlinked_reports_directory_is_refused(self):
        self.seed_files()
        reports = self.home / ur.REPORTS_SUBDIR
        moved = self.home / "elsewhere"
        reports.rename(moved)
        reports.symlink_to(moved)
        rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertEqual({}, self.store.records)

    def test_the_store_is_checked_again_once_the_lock_is_held(self):
        # A --reset-ledger held the lock while the export waited: it archived
        # both files and left its marker. The export must not seed an empty state.
        self.seed_files()

        def reset_while_waiting(path):
            (self.home / ur.LEDGER_FILENAME).unlink()
            (self.home / ur.GUARDS_FILENAME).unlink()
            (self.home / ur.RESET_MARKER_FILENAME).write_text("{}")
            return mock.Mock()

        with mock.patch.object(ur, "acquire_lock", side_effect=reset_while_waiting):
            rc, line = self.export()
        self.assertEqual({}, self.store.records)
        self.assertNotEqual("seeded", line)

    def test_no_ledger_means_nothing_to_seed(self):
        rc, line = self.export()
        self.assertEqual((0, {}), (rc, self.store.records))
        self.assertIn("nothing to seed", line)

    def test_a_store_that_refuses_the_seed_exits_two(self):
        self.seed_files()
        self.store.refuse_reads = report_status.ReportStoreUnavailable("HTTP 404 not_found", 404)
        rc, line = self.export()
        self.assertEqual(ur.EXIT_USAGE, rc)
        self.assertIn("could not take the seed", line)


class BrokerStateChoiceTest(unittest.TestCase):
    """Which runs keep the broker's records (#5619): profile work, never the shell sandbox."""

    def choose(self, task="task-1", store="broker", trigger=ur.AUDIT_ID, repo="acme/fleet"):
        broker = mock.Mock(spec=report_status.BrokerReportStore)
        chosen = broker if store == "broker" else "/opt/data/fleet-audit/reports"
        repo_of = mock.Mock(side_effect=repo) if isinstance(repo, Exception) else mock.Mock(return_value=repo)
        with mock.patch.object(report_status, "task_id_from_credential", return_value=task), \
                mock.patch.object(report_status, "select_report_store", return_value=(chosen, "line")), \
                mock.patch.object(report_status, "BrokerReportStore", type(broker)), \
                mock.patch.object(report_status, "task_trigger_stream", return_value=trigger), \
                mock.patch.object(audit_report, "shadow_store_repo", repo_of):
            return ur.broker_state()

    def test_the_shell_sandbox_keeps_the_file_store_with_the_switch_on(self):
        # The shell has FLEET_AUDIT_REPORT_STORE=broker too, and no task credential.
        self.assertIsNone(self.choose(task=None))
        self.assertIsNone(self.choose(task=""))

    def test_the_file_store_switch_keeps_the_file_store(self):
        self.assertIsNone(self.choose(store="file"))

    def test_a_scheduled_run_writes_its_own_stream_or_its_canarys(self):
        for trigger in (ur.AUDIT_ID, ur.AUDIT_ID + ur.CANARY_STREAM_SUFFIX):
            with self.subTest(trigger=trigger):
                state = self.choose(trigger=trigger)
                self.assertEqual((trigger, "task-1", True, "acme/fleet"), (state.stream, state.run, state.writes, state.repo))

    def test_another_audits_schedule_or_no_trigger_reads_this_audits_stream_and_writes_nothing(self):
        for trigger in ("fleet-consistency-drift", None):
            with self.subTest(trigger=trigger):
                state = self.choose(trigger=trigger)
                self.assertEqual((ur.AUDIT_ID, False), (state.stream, state.writes))

    def test_an_unreadable_install_key_is_one_line_not_a_traceback(self):
        with self.assertRaises(ur.StateUnreadable):
            self.choose(repo=RuntimeError("managed_repos could not be read"))

    def test_main_on_the_shell_takes_the_lock_as_before(self):
        with mock.patch.object(ur, "broker_state", return_value=None), \
                mock.patch.object(ur, "acquire_lock", return_value=None) as lock, \
                mock.patch.object(ur, "discover_fleet", return_value=mock.Mock()), \
                mock.patch.object(ur, "exit_projects_text", return_value=""), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(0, ur.main(["--full", "--scope-projects", PROJECT]))
        lock.assert_called_once()


class LatestReportTest(unittest.TestCase):
    """`--latest-report` (#5619): the newest full report, from the files in the shell or the records on profile work."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def files(self):
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ur.empty_ledger())
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, {**ur.empty_guards(), "guards": [{"kind": "risk", "cluster": SEEDED}]})
        reports = self.home / ur.REPORTS_SUBDIR
        reports.mkdir()
        (reports / "20261122T180159Z.md").write_text("# the report\n")
        ur.write_json_atomically(reports / "20261122T180159Z.json", {
            "generated_at": "2026-11-22T18:01:59Z", "fleet": [SEEDED, GEMMA],
            "reviews": [{"cluster": SEEDED, "gate": "clear", "what_failed": [{"pod": "x"}]}],
            "unchanged": [{"cluster": GEMMA, "versions": {}}],
            "upgrading": [{"cluster": "p/l/rolling", "operation": "op", "settling": True, "waiting": 2}],
            "guards": [{"kind": "risk", "cluster": SEEDED}],
        })
        (reports / ur.LATEST_REPORT_LINK).symlink_to("20261122T180159Z.md")

    def shell(self):
        with mock.patch.object(ur, "broker_state", return_value=None):
            return ur.latest_report(self.home)

    def test_the_shell_reads_the_newest_full_report_and_the_guards(self):
        self.files()
        report = self.shell()
        self.assertEqual(str(self.home / ur.REPORTS_SUBDIR / "20261122T180159Z.md"), report["source"])
        self.assertEqual(("2026-11-22T18:01:59Z", "# the report\n"), (report["generated_at"], report["markdown"]))
        self.assertEqual([{"cluster": SEEDED, "gate": "clear"}], report["index"]["reviews"])
        self.assertEqual([GEMMA], report["index"]["unchanged"])
        self.assertEqual([{"cluster": "p/l/rolling", "settling": True}], report["index"]["upgrading"])
        self.assertEqual([{"kind": "risk", "cluster": SEEDED}], report["guards"])
        self.assertNotIn("what_failed", json.dumps(report["index"]))

    def test_no_full_run_yet_is_no_source(self):
        report = self.shell()
        self.assertEqual((None, "", []), (report["source"], report["markdown"], report["guards"]))

    def profile(self, store):
        state = ur.BrokerState(store, ur.AUDIT_ID, "acme/fleet", "task-2", False)
        with mock.patch.object(ur, "broker_state", return_value=state):
            return ur.latest_report(self.home)

    def test_profile_work_reads_the_current_records(self):
        store = MemoryRecordStore()
        store.records[(report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "task-1")] = ur._record_bytes(
            {"version": 1, "run_id": "task-1", "markdown": "# from the record\n",
             "index": {"generated_at": "2026-12-01T18:00:00Z", "reviews": [], "unchanged": [SEEDED], "upgrading": []}})
        store.records[(report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, "task-1")] = ur._record_bytes(
            {"version": 1, "run_id": "task-1", "ledger": ur.empty_ledger(), "guards": {**ur.empty_guards(), "guards": [{"kind": "failure"}]}})
        store.writer = f"builtin-schedule:{ur.AUDIT_ID}:task-1"
        store.ring["20261201T180000.000000Z"] = store.writer
        report = self.profile(store)
        self.assertIn("report-task-1", report["source"])
        self.assertEqual(("2026-12-01T18:00:00Z", "# from the record\n"), (report["generated_at"], report["markdown"]))
        self.assertEqual([SEEDED], report["index"]["unchanged"])
        self.assertEqual([{"kind": "failure"}], report["guards"])
        # Nothing read from the files: there are none on profile work.
        self.assertEqual([], list(self.home.iterdir()))

    def test_profile_work_with_only_the_seed_reads_the_seed(self):
        store = MemoryRecordStore()
        store.records[(report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "seed")] = ur._record_bytes(
            {"version": 1, "run_id": "seed", "markdown": "# seeded\n", "index": {"generated_at": "2026-11-22T18:01:59Z"}})
        report = self.profile(store)
        self.assertIn("report-seed", report["source"])
        # No state record for the seed's run: its guards are unknown, not none.
        self.assertIsNone(report["guards"])
        # A record that predates the index's newer keys reads them as null.
        self.assertIsNone(report["index"]["unchanged"])

    def test_profile_work_with_no_report_yet_is_no_source(self):
        report = self.profile(MemoryRecordStore())
        self.assertIsNone(report["source"])

    def test_the_shells_guards_are_the_reports_not_the_live_file(self):
        self.files()
        # A crash state: guards.json gone beside a live ledger. The report's own guards still answer.
        (self.home / ur.GUARDS_FILENAME).unlink()
        self.assertEqual([{"kind": "risk", "cluster": SEEDED}], self.shell()["guards"])
        # A later scoped run's guards in the live file don't leak into the full report's.
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, {**ur.empty_guards(), "guards": [{"kind": "failure", "cluster": "later"}]})
        self.assertEqual([{"kind": "risk", "cluster": SEEDED}], self.shell()["guards"])

    def test_a_malformed_twin_is_one_line(self):
        self.files()
        twin = self.home / ur.REPORTS_SUBDIR / "20261122T180159Z.json"
        for body in ("[]", "{", "7"):
            with self.subTest(body=body):
                twin.write_text(body)
                with self.assertRaises(ur.StateUnreadable):
                    self.shell()
        twin.write_text('{"reviews": [1, {"cluster": "c", "gate": "clear"}]}')
        self.assertEqual([{"cluster": "c", "gate": "clear"}], self.shell()["index"]["reviews"])

    def test_the_guards_are_the_reports_own_runs(self):
        # Run task-2 saved its state and its report write failed: the report is task-1's, and so are the guards.
        store = MemoryRecordStore()
        for run, kind in (("task-1", "one"), ("task-2", "two")):
            store.records[(report_status.STATE_RECORD_PREFIX, ur.AUDIT_ID, run)] = ur._record_bytes(
                {"version": 1, "run_id": run, "ledger": ur.empty_ledger(), "guards": {**ur.empty_guards(), "guards": [{"kind": kind}]}})
        store.records[(report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "task-1")] = ur._record_bytes(
            {"version": 1, "run_id": "task-1", "markdown": "# one\n", "index": {}})
        store.writer = f"builtin-schedule:{ur.AUDIT_ID}:task-2"
        store.ring["20261202T180000.000000Z"] = f"builtin-schedule:{ur.AUDIT_ID}:task-1"
        store.ring["20261203T180000.000000Z"] = store.writer
        report = self.profile(store)
        self.assertIn("report-task-1", report["source"])
        self.assertEqual([{"kind": "one"}], report["guards"])

    def test_a_seed_with_no_report_in_it_is_no_source(self):
        # Exported from a store with no full report: the seed's report record is empty.
        store = MemoryRecordStore()
        store.records[(report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "seed")] = ur._record_bytes(
            {"version": 1, "run_id": "seed", "markdown": "", "index": ur.report_index({})})
        report = self.profile(store)
        self.assertEqual((None, ""), (report["source"], report["markdown"]))

    def test_a_twin_with_fields_of_the_wrong_type_reads_them_as_absent(self):
        self.files()
        twin = self.home / ur.REPORTS_SUBDIR / "20261122T180159Z.json"
        for body in ('{"sections": 1}', '{"reviews": 1}', '{"sections": {"errors": 5}}', '{"unchanged": "x", "upgrading": [1]}'):
            with self.subTest(body=body):
                twin.write_text(body)
                report = self.shell()
                self.assertEqual("# the report\n", report["markdown"])
                self.assertEqual({"errors": 0, "warnings": 0}, report["index"]["counts"])

    def test_a_missing_twin_reads_as_unknown_not_none(self):
        self.files()
        (self.home / ur.REPORTS_SUBDIR / "20261122T180159Z.json").unlink()
        report = self.shell()
        self.assertEqual("# the report\n", report["markdown"])
        self.assertIsNone(report["guards"])
        self.assertIsNone(report["generated_at"])
        self.assertTrue(all(value is None for value in report["index"].values()), report["index"])

    def test_an_unreadable_twin_names_the_file(self):
        self.files()
        twin = self.home / ur.REPORTS_SUBDIR / "20261122T180159Z.json"
        twin.write_bytes(b"\xff\xfe not utf-8")
        with self.assertRaises(ur.StateUnreadable) as caught:
            self.shell()
        self.assertIn(str(twin), str(caught.exception))
        twin.unlink()
        twin.symlink_to(self.home / ur.GUARDS_FILENAME)
        with self.assertRaises(ur.StateUnreadable) as caught:
            self.shell()
        self.assertIn(str(twin), str(caught.exception))

    def test_a_fifo_at_the_twins_name_is_refused_not_waited_on(self):
        self.files()
        twin = self.home / ur.REPORTS_SUBDIR / "20261122T180159Z.json"
        twin.unlink()
        os.mkfifo(twin)
        result: list = []

        def read():
            try:
                self.shell()
                result.append("read")
            except ur.StateUnreadable as exc:
                result.append(exc)

        worker = threading.Thread(target=read, daemon=True)
        worker.start()
        worker.join(timeout=5)
        if worker.is_alive():
            # Unblock the hung open before failing, so the test run doesn't hang.
            with open(twin, "w"):
                pass
            self.fail("the reader blocked on a FIFO at the twin's name")
        self.assertIsInstance(result[0], ur.StateUnreadable)

    def test_a_malformed_report_record_is_one_line(self):
        for name, body in (
            ("not an object", b"[]"),
            ("another version", ur._record_bytes({"version": 9, "run_id": "seed", "index": {}})),
            ("no index", ur._record_bytes({"version": 1, "run_id": "seed", "index": []})),
        ):
            with self.subTest(name):
                store = MemoryRecordStore()
                store.records[(report_status.REPORT_RECORD_PREFIX, ur.AUDIT_ID, "seed")] = body
                with self.assertRaises(ur.StateUnreadable):
                    self.profile(store)

    def test_a_store_that_cant_answer_is_one_line(self):
        store = MemoryRecordStore()
        store.refuse_reads = report_status.ReportStoreUnavailable("HTTP 503", 503)
        with self.assertRaises(ur.StateUnreadable):
            self.profile(store)

    def test_main_prints_the_report_as_json(self):
        self.files()
        self.addCleanup(ur.declared_scope.set, None, None, None)
        with mock.patch.object(ur, "broker_state", return_value=None), \
                mock.patch.dict(os.environ, {"KUBEAGENTS_SCOPE_DECLARED": "true"}), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, ur.main(["--latest-report"]))
        self.assertEqual("# the report\n", json.loads(out.getvalue())["markdown"])

    def test_it_takes_no_other_flag(self):
        for extra in (["--full"], ["--export-state"], ["--probe-lock"], ["--cluster", "p/l/c"], ["--ledger", "/x"],
                      ["--scope-network-hosts", "host-project"], ["--project", ""], ["--ledger", ""]):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.EXIT_USAGE, ur.main(["--latest-report", *extra]))
                self.assertIn("--latest-report takes no other", err.getvalue())


class LedgerAndGuardsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def collect(self, fleet=None, now=NOW, session=None, **overrides):
        fleet = fleet or FakeFleet()
        session = FakeSession() if session is None else session
        with redirect_stderr(io.StringIO()):
            return ur.collect(args(**overrides), run=fleet, now=now, session=session), fleet

    def test_ledger_round_trip_makes_the_second_run_quiet(self):
        result, _ = self.collect()
        self.assertEqual([r["cluster"] for r in result["reviews"]], [GEMMA, SEEDED])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(ledger["clusters"][SEEDED]["control_plane"], "1.35.8-gke.1380001")
        self.assertEqual(ledger["clusters"][SEEDED]["node_pools"]["pinned-inference-pool"], "1.35.8-gke.1380001")
        self.assertEqual(ledger["clusters"][SEEDED]["last_run"], "2026-10-08T18:00:00Z")
        second, _ = self.collect()
        self.assertEqual(second["reviews"], [])
        self.assertEqual([u["cluster"] for u in second["unchanged"]], [GEMMA, SEEDED])

    def test_dry_run_writes_nothing(self):
        result, _ = self.collect(dry_run=True, output=str(self.home / "out.json"), manifest_file=str(self.home / "manifest.json"))
        self.assertTrue(result["dry_run"])
        self.assertIn(ur.SECTION_ERRORS, result["report"])
        # None of the five artefacts: the report and its link, the JSON, the manifest, the guards,
        # the ledger.
        self.assertFalse((self.home / ur.REPORTS_SUBDIR).exists())
        self.assertFalse((self.home / "out.json").exists())
        self.assertFalse((self.home / "manifest.json").exists())
        self.assertFalse((self.home / ur.GUARDS_FILENAME).exists())
        self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
        # The kubeconfigs the reads fetch are working files under HERMES_HOME, not store artefacts.
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [".kubeconfigs"])

    def test_output_json_carries_every_section(self):
        out = self.home / "out.json"
        result, _ = self.collect(output=str(out))
        doc = json.loads(out.read_text())
        self.assertEqual(doc["generated_at"], "2026-10-08T18:00:00Z")
        self.assertEqual(doc["since"], "2026-09-24T18:00:00Z")
        seeded = next(r for r in doc["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual(seeded["what_happened"]["status"], "new")
        self.assertEqual(len(seeded["what_happened"]["operations"]), 4)
        self.assertEqual(seeded["what_happened"]["symptom_window_start"], "2026-10-06T04:22:12Z")
        self.assertTrue(seeded["what_failed"])
        self.assertNotIn("spec_text", json.dumps(doc))
        self.assertTrue(seeded["mitigations"])
        self.assertTrue(all(m["entry"] in ur.MITIGATIONS for m in seeded["mitigations"]))
        self.assertEqual({g["entry"] for g in seeded["guards"] if g["kind"] == ur.GUARD_KIND_FAILURE}, {None, 1, 2, 14})
        self.assertEqual([g["check"] for g in seeded["guards"] if g["entry"] is None], [ur.CHECK_SYMPTOM_UNCLASSIFIED])
        self.assertEqual({g["entry"] for g in seeded["guards"] if g["kind"] == ur.GUARD_KIND_RISK}, {1, 4, 12, 13, 14, 17, 18, 19, 20})
        self.assertEqual(doc["guards"], result["guards"])
        self.assertEqual(seeded["baseline"]["shapes"], 9)
        self.assertEqual(seeded["next_upgrade"]["target"], "1.35.8-gke.1225000")
        sections = doc["sections"]
        self.assertEqual([(i["cluster"], i["object"], i["entries"]) for i in sections["errors"]], [(SEEDED, INFERENCE, "2"), (SEEDED, "seeded-capacity/PodDisruptionBudget/inference-server", "1")])
        self.assertEqual([i["object"] for i in sections["warnings"]], [KUBE_DNS, TUNER, PAYMENTS, "seeded-stall/Deployment/inventory-api"])
        inference_row = next(s for r in doc["reviews"] for s in r["what_failed"] if s["object"] == INFERENCE)
        self.assertEqual((inference_row["onset_source"], inference_row["new_pods"], inference_row["pre_existing_pods"]), (ur.ONSET_FROM_POD, ["inference-server-778b78fdb8-ld26r", "inference-server-778b78fdb8-zxlkz"], ["inference-server-778b78fdb8-cp2pf"]))
        self.assertEqual([(c["cluster"], c["incidents"]) for c in sections["info"]["clean"]], [(GEMMA, 2), (SEEDED, 4)])
        self.assertEqual((sections["info"]["unchanged"], sections["info"]["failed_reads"]), ([], []))

    def test_guards_file_merges_new_seen_again_and_gone(self):
        seen = "2026-10-08T18:00:00Z"
        fresh = ur.guards_for(SEEDED, symptoms_of("seeded-a"), seen)
        first = ur.merge_guards(ur.empty_guards(), fresh, {SEEDED}, seen)
        ids = {g["id"] for g in first["guards"]}
        self.assertEqual(ids, {ur.guard_id(SEEDED, 14, PAYMENTS), ur.guard_id(SEEDED, 2, INFERENCE), ur.guard_id(SEEDED, 1, "seeded-capacity/PodDisruptionBudget/inference-server"), ur.guard_id(SEEDED, None, "seeded-stall/Deployment/inventory-api")})
        self.assertTrue(all(g["first_seen"] == g["last_seen"] == seen for g in first["guards"]))
        # Seen again under a replacement pod: the owner key matches, so
        # last_seen moves and first_seen stays; an unreviewed cluster's guard is kept.
        other = {**first["guards"][0], "id": ur.guard_id(GEMMA, 7, "apps/Deployment/x"), "cluster": GEMMA, "entry": 7}
        first["guards"].append(other)
        later = "2026-10-15T18:00:00Z"
        replaced = {**READS["seeded-a"], "pods": rename_pod(READS["seeded-a"]["pods"], "payments-api-79b77b8c67-vfrh9", "payments-api-79b77b8c67-zz9zz")}
        second = ur.merge_guards(first, ur.guards_for(SEEDED, symptoms_of("seeded-a", reads=replaced), later), {SEEDED}, later)
        self.assertEqual(len(second["guards"]), 5)
        payments = next(g for g in second["guards"] if g["entry"] == 14)
        self.assertEqual((payments["first_seen"], payments["last_seen"]), (seen, later))
        self.assertIn("e.g. payments-api-79b77b8c67-zz9zz", payments["evidence"])
        self.assertIn(other["id"], {g["id"] for g in second["guards"]})
        # Gone: the owner reviewed again with no pod showing the symptom drops it.
        healthy = {**READS["seeded-a"], "pods": [p for p in READS["seeded-a"]["pods"] if "payments-api" not in p["metadata"]["name"]]}
        third = ur.merge_guards(second, ur.guards_for(SEEDED, symptoms_of("seeded-a", reads=healthy), later), {SEEDED}, later)
        self.assertNotIn(14, {g["entry"] for g in third["guards"]})
        self.assertIn(other["id"], {g["id"] for g in third["guards"]})

    def test_unreachable_cluster_is_recorded_not_fatal(self):
        result, _ = self.collect(FakeFleet(broken=["gemma-gpu-upgraded"]))
        gemma = next(r for r in result["reviews"] if r["cluster"] == GEMMA)
        self.assertFalse(gemma["reviewed"])
        self.assertEqual(len(gemma["read_errors"]), 1)
        self.assertIn("get-credentials rc=1", gemma["read_errors"][0])
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertTrue(seeded["reviewed"])
        report = ur.render_report(result)
        self.assertIn(f"- {GEMMA}: get-credentials rc=1", report.split(ur.INFO_FAILED_READS)[1])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertIsNone(ledger["clusters"][GEMMA]["last_run"])
        self.assertEqual(ledger["clusters"][SEEDED]["last_run"], "2026-10-08T18:00:00Z")
        # Next run: still new, so it is retried rather than read as unchanged.
        again, _ = self.collect(FakeFleet())
        self.assertEqual([(r["cluster"], r["what_happened"]["status"]) for r in again["reviews"]], [(GEMMA, "new")])

    def test_owners_read_failure_keys_by_the_intermediate(self):
        result, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "owners")]))
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertFalse(seeded["reviewed"])  # owners is a core read: a partial review
        self.assertEqual(seeded["partial"], ["owners"])
        self.assertIn("seeded-debug/ReplicaSet/payments-api-79b77b8c67", {g["object"] for g in seeded["guards"]})

    def test_pods_failing_after_a_first_run_keeps_guards_and_last_run(self):
        first, _ = self.collect()
        before = {g["id"] for g in first["guards"] if g["cluster"] == SEEDED}
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        second, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=later, cluster=[SEEDED])
        after = {g["id"] for g in second["guards"] if g["cluster"] == SEEDED}
        # Every guard is kept; the partial review's event rows (no pod list to collapse them into)
        # add event-only unclassified guards of their own, so the set grows: an `all` over the
        # new guards alone would hold on an empty set.
        self.assertTrue(before <= after)
        self.assertTrue(after - before)
        self.assertTrue(all(g["entry"] is None and g["source"] == ur.GUARD_SOURCE_EVENT for g in second["guards"] if g["cluster"] == SEEDED and g["id"] not in before))
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(ledger["clusters"][SEEDED]["last_run"], "2026-10-08T18:00:00Z")
        self.assertEqual(ledger["clusters"][SEEDED]["partial_read"], "2026-10-15T18:00:00Z")
        review = second["reviews"][0]
        self.assertFalse(review["reviewed"])
        self.assertEqual(review["partial"], ["pods"])
        self.assertIn(ur.PARTIAL_READ_TEXT.format(failed="pods"), ur.render_report(second))
        self.assertNotIn("the guards were kept", ur.render_report(second))
        # The next ordinary run re-selects it and, reading in full, reviews it.
        third, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertIn(SEEDED, [r["cluster"] for r in third["reviews"]])
        self.assertNotIn("partial_read", ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED])
        # Shape reads failing drop only the guards those reads feed, and only if they answered: none here.
        fourth, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "storage"), ("seeded-a", "workloads")]), now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        self.assertEqual({g["id"] for g in fourth["guards"] if g["cluster"] == SEEDED}, before)
        self.assertTrue(fourth["reviews"][0]["reviewed"])

    def test_a_state_file_this_uid_cannot_read_is_reported_not_set_aside(self):
        # A permission problem is an ownership problem, not corruption: the file stays where it is,
        # the run stops with the store's denied line naming the path, and no crash record is written.
        self.collect()
        ledger = self.home / ur.LEDGER_FILENAME
        real_open = open

        def deny(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path) == ledger:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", deny):
            with self.assertRaises(PermissionError):
                ur.load_json(ledger, {}, now=NOW)
            with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
        self.assertIn(f"{ledger}: Permission denied", err.getvalue())
        self.assertNotIn("unreadable", err.getvalue())
        self.assertTrue(ledger.exists())
        self.assertEqual(list(self.home.glob("*.unreadable-*")), [])

    def test_corrupt_or_foreign_state_is_set_aside_and_the_run_refused(self):
        (self.home / ur.LEDGER_FILENAME).write_text(json.dumps({"version": 99, "clusters": {"keep": {}}}))
        with self.assertRaises(ur.StateUnreadable):
            self.collect()
        aside = next(p for p in self.home.glob(ur.LEDGER_FILENAME + ".unreadable-*"))
        self.assertEqual(json.loads(aside.read_text())["version"], 99)
        self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
        self.assertFalse((self.home / ur.GUARDS_FILENAME).exists())
        # Through main: one line, exit 2, nothing written; a missing ledger is a first run.
        (self.home / ur.GUARDS_FILENAME).write_text("{not json")
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                rc = ur.main(["--full", "--scope-projects", PROJECT, "--no-report"])
        self.assertEqual(rc, ur.EXIT_USAGE)
        self.assertIn("crash record, not a re-baseline", err.getvalue())
        self.assertIn(ur.EXIT_PROJECTS_FORMAT.format(projects=PROJECT, note=""), err.getvalue())
        self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
        # The crash record blocks a fresh start until it is archived.
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
                # The reset archives the ledger's record and the live (broken) guards file: the next
                # run is a baseline, both files written together.
                self.assertEqual(ur.main(["--reset-ledger"]), 0)
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), 0)
                self.assertTrue((self.home / ur.LEDGER_FILENAME).exists() and (self.home / ur.GUARDS_FILENAME).exists())
                # A broken guards file beside the live ledger is met next: set aside, and its record
                # blocks like the ledger's.
                (self.home / ur.GUARDS_FILENAME).write_text("{not json")
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
                self.assertTrue(list(self.home.glob(ur.GUARDS_RECORD_GLOB)))
                with redirect_stderr(io.StringIO()) as err2:
                    self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
                self.assertIn("guards.json.unreadable-", err2.getvalue())
                self.assertIn(f"Restore it as {ur.GUARDS_FILENAME}", err2.getvalue())
                self.assertEqual(ur.main(["--reset-ledger"]), 0)
                rc = ur.main(["--full", "--scope-projects", PROJECT, "--no-report"])
        self.assertEqual(rc, 0)
        # Both files' records sit in the archive, and neither beside the live files.
        self.assertEqual(sorted({p.name.split(".unreadable-")[0] for p in (self.home / ur.ARCHIVE_SUBDIR).rglob("*.unreadable-*")}), sorted({ur.GUARDS_FILENAME, ur.LEDGER_FILENAME}))
        self.assertEqual([p.name for p in self.home.glob("*.unreadable-*")], [])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["version"], ur.LEDGER_VERSION)

    def test_lock_is_waited_for_ten_minutes_polling(self):
        lock_path = self.home / ur.LOCK_FILENAME
        held = ur.acquire_lock(lock_path)
        self.assertIsNotNone(held)
        try:
            # A fake clock advanced by each sleep: the budget is two minutes in fifteen-second polls
            # (the SOP runs the collector in the foreground under a 600-second budget), then None.
            now = [0.0]
            slept = []

            def sleep(seconds):
                slept.append(seconds)
                now[0] += seconds

            self.assertIsNone(ur.acquire_lock(lock_path, sleep=sleep, clock=lambda: now[0]))
            self.assertEqual((sum(slept), len(slept), ur.LOCK_WAIT, ur.LOCK_POLL_INTERVAL), (120.0, 8, timedelta(minutes=2), timedelta(seconds=15)))
            # Released during the wait: the lock is taken and the run proceeds.
            released = []

            def release_then_sleep(seconds):
                slept.append(seconds)
                if len(released) == 2:
                    held.close()
                released.append(seconds)

            taken = ur.acquire_lock(lock_path, sleep=release_then_sleep, clock=lambda: 0.0)
            self.assertIsNotNone(taken)
            taken.close()
        finally:
            with contextlib_suppress(ValueError, OSError):
                held.close()
        # Through main: a second run waits the (patched) budget, prints the one line with the wait, writes nothing.
        held = ur.acquire_lock(lock_path)
        try:
            with mock.patch.object(ur, "LOCK_WAIT", timedelta(seconds=0.05)), mock.patch.object(ur, "LOCK_POLL_INTERVAL", timedelta(seconds=0.01)):
                with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                        rc = ur.main(["--full", "--scope-projects", PROJECT])
                self.assertEqual(rc, 0)
                line = out.getvalue().strip()
                self.assertTrue(line.startswith(ur.lock_held_line(lock_path, timedelta(seconds=0.05))), line)
                self.assertTrue(line.endswith(ur.EXIT_PROJECTS_FORMAT.format(projects=PROJECT, note="")), line)
                self.assertIn("waited 0 min for it; nothing written", out.getvalue())
                self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
                # Released while the second run waits: it takes the lock and runs.
                threading.Timer(0.02, held.close).start()
                with mock.patch.object(ur, "LOCK_WAIT", timedelta(seconds=5)):
                    with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                            rc = ur.main(["--full", "--scope-projects", PROJECT, "--no-report"])
                self.assertEqual(rc, 0)
                self.assertIn(ur.SECTION_ERRORS, out.getvalue())
                self.assertTrue((self.home / ur.LEDGER_FILENAME).exists())
        finally:
            with contextlib_suppress(ValueError, OSError):
                held.close()

    def test_lock_is_read_only_world_readable_and_only_contention_is_retried(self):
        store = self.home / "nested" / "store"
        lock_path = store / ur.LOCK_FILENAME
        # Under a hardened umask the lock is still 0644 and the store's directories 0755, made the
        # report store's way; a root hand run hands what it creates to the store's owner (below).
        mask = os.umask(0o077)
        try:
            held = ur.acquire_lock(lock_path)
        finally:
            os.umask(mask)
        self.assertIsNotNone(held)
        self.assertFalse(held.writable())
        # The store's directory and the parents it had to make are the store's, at its mode.
        self.assertEqual((stat.S_IMODE(lock_path.stat().st_mode), stat.S_IMODE(store.stat().st_mode), stat.S_IMODE((self.home / "nested").stat().st_mode)), (ur.LOCK_FILE_MODE, ur.STORE_DIR_MODE, ur.STORE_DIR_MODE))
        self.assertEqual((ur.STORE_DIR_MODE, ur.STORE_FILE_MODE), (0o755, 0o644))
        held.close()
        # A lock file left read-only by another uid still opens: flock(2) needs no writable descriptor.
        lock_path.chmod(0o444)
        again = ur.acquire_lock(lock_path)
        self.assertIsNotNone(again)
        again.close()
        # Only contention is retried: a filesystem that refuses flock raises at once, without a wait,
        # rather than spending the budget and blaming a run that does not exist.
        slept = []
        with mock.patch.object(ur.fcntl, "flock", side_effect=OSError(errno.ENOLCK, "No locks available")):
            with self.assertRaises(OSError) as caught:
                ur.acquire_lock(lock_path, sleep=slept.append, clock=lambda: 0.0)
        self.assertEqual((caught.exception.errno, slept), (errno.ENOLCK, []))
        # The store's files follow the same rule: 0644 whatever the writer's umask, for the JSON
        # (ledger, guards, manifest) and the report alike, with their directories 0777.
        mask = os.umask(0o077)
        try:
            ur.write_json_atomically(store / "deep" / "doc.json", {"a": 1})
            ur.write_report(store / "reports" / "r.md", "# r\n")
        finally:
            os.umask(mask)
        self.assertEqual(stat.S_IMODE((store / "deep").stat().st_mode), ur.STORE_DIR_MODE)
        self.assertEqual(stat.S_IMODE((store / "deep" / "doc.json").stat().st_mode), ur.STORE_FILE_MODE)
        self.assertEqual(stat.S_IMODE((store / "reports" / "r.md").stat().st_mode), ur.STORE_FILE_MODE)
        self.assertEqual(ur.STORE_FILE_MODE, 0o644)
        # A run as root hands every directory and file it creates, and the lock, to the owner of the
        # nearest directory that already existed, as the report store's `_adopt_owner` does, so the
        # uid-1000 tick writes after a root hand run without a world-writable directory.
        chowns = []
        fresh = self.home / "root-run" / "store"
        with mock.patch.object(os, "geteuid", return_value=ur.ROOT_UID), mock.patch.object(os, "fchown", side_effect=lambda fd, uid, gid: chowns.append((os.fstat(fd).st_ino, uid, gid))):
            ur.make_store_dir(fresh)
            ur.write_json_atomically(fresh / "doc.json", {"a": 1})
            ur.write_report(fresh / "r.md", "# r\n", link=False)
            held = ur.acquire_lock(fresh / ur.LOCK_FILENAME)
            held.close()
        owner = self.home.stat()
        self.assertTrue(chowns and all((uid, gid) == (owner.st_uid, owner.st_gid) for _, uid, gid in chowns), chowns)
        # Through the descriptor, never the path: the inodes handed over are the two directories, the
        # two files (staged under random names and renamed into place) and the lock, nothing else.
        self.assertEqual({ino for ino, _, _ in chowns}, {p.stat().st_ino for p in (self.home / "root-run", fresh, fresh / "doc.json", fresh / "r.md", fresh / ur.LOCK_FILENAME)})

    def test_an_existing_store_directory_is_left_as_found_and_a_denied_store_is_one_line(self):
        # The report store's rule touches only the directories it makes. A store directory that
        # already exists root-owned at 0777 (a run under the earlier world-writable rule, or an
        # operator's chmod to let the tick in) keeps its mode and its owner under a root run, since
        # tightening it to 0755 without handing it over would lock the uid-1000 tick out of a store
        # it could write before; a child the root run makes under it is 0755 and that directory's
        # owner's.
        opened = self.home / "opened"
        opened.mkdir()
        opened.chmod(0o777)
        chowns = []
        with mock.patch.object(os, "geteuid", return_value=ur.ROOT_UID), mock.patch.object(os, "fchown", side_effect=lambda fd, uid, gid: chowns.append((os.fstat(fd).st_ino, uid, gid))):
            ur.make_store_dir(opened)
            self.assertEqual((stat.S_IMODE(opened.stat().st_mode), chowns), (0o777, []))
            ur.make_store_dir(opened / "reports")
        owner = opened.stat()
        self.assertEqual((stat.S_IMODE(opened.stat().st_mode), stat.S_IMODE((opened / "reports").stat().st_mode)), (0o777, ur.STORE_DIR_MODE))
        self.assertEqual(chowns, [((opened / "reports").stat().st_ino, owner.st_uid, owner.st_gid)])
        # A store path this uid cannot write is one stderr line, exit 2, nothing on stdout and no
        # traceback, the owner named when it is another uid's and the run's projects at the end for
        # the recovery `finish`; the lock, when it was taken, is released on the way out.
        denied = PermissionError(errno.EACCES, "Permission denied", str(self.home / "reports" / ".r.md.tmp"))
        (self.home / "reports").mkdir()
        uid = self.home.stat().st_uid
        # This uid's own store names no owner: the run's uid is the store's owner as the test's own
        # fact, so the line does not depend on who runs the suite.
        with mock.patch.object(os, "geteuid", return_value=uid):
            self.assertEqual(ur.store_denied_line(denied), ur.STORE_DENIED_FORMAT.format(path=denied.filename, error="Permission denied", note=""))
        with mock.patch.object(os, "geteuid", return_value=uid + 1):
            self.assertEqual(ur.store_denied_line(denied), ur.STORE_DENIED_FORMAT.format(path=denied.filename, error="Permission denied", note=ur.STORE_OWNER_NOTE_FORMAT.format(where=self.home / "reports", owner=uid, uid=uid + 1)))
        tail = ur.EXIT_PROJECTS_FORMAT.format(projects=PROJECT, note="")
        full = ["--full", "--scope-projects", PROJECT, "--no-report"]
        for target, flags, ending in (("acquire_lock", full, tail), ("collect", full, tail), ("probe_lock", ["--probe-lock"], ""), ("reset_ledger", ["--reset-ledger"], "")):
            with self.subTest(target=target):
                with mock.patch.object(ur, target, side_effect=denied), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                        rc = ur.main(flags)
                self.assertEqual((rc, out.getvalue(), err.getvalue().splitlines()[-1]), (ur.EXIT_USAGE, "", ur.store_denied_line(denied) + ending))
                self.assertNotIn("Traceback", err.getvalue())
        held = ur.acquire_lock(self.home / ur.LOCK_FILENAME, wait=timedelta(0))
        self.assertIsNotNone(held)
        held.close()

    def test_a_root_run_follows_no_symlink_planted_in_the_store(self):
        # The store's directories are the uid-1000 agent's, so the agent's own account can plant a
        # symlink under a name a root hand run would write: the report's staging name, the lock, a
        # store directory. The report is staged under a random name made with O_EXCL with its mode and
        # owner set through the descriptor; the lock is opened with O_NOFOLLOW and refused as a symlink;
        # a directory is set through a descriptor opened without following. The targets stay untouched.
        target = self.home / "target"
        target.write_text("root's secret")
        target.chmod(0o600)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        elsewhere = Path(outside.name) / "elsewhere"
        elsewhere.mkdir()
        elsewhere.chmod(0o700)
        store = self.home / "store"
        ur.make_store_dir(store / ur.REPORTS_SUBDIR)
        (store / ur.REPORTS_SUBDIR / "r.md.tmp").symlink_to(target)
        (store / ur.LOCK_FILENAME).symlink_to(target)
        (store / ur.ARCHIVE_SUBDIR).symlink_to(elsewhere)
        chowned = []
        linked_dir = store / ur.ARCHIVE_SUBDIR
        (elsewhere / "20260101T000000Z.md").write_text("theirs")
        with mock.patch.object(os, "geteuid", return_value=ur.ROOT_UID), mock.patch.object(os, "fchown", side_effect=lambda fd, uid, gid: chowned.append(os.fstat(fd).st_ino)):
            ur.write_report(store / ur.REPORTS_SUBDIR / "r.md", "# r\n", link=False)
            with self.assertRaises(ur.StateUnreadable) as caught:
                ur.acquire_lock(store / ur.LOCK_FILENAME)
            # A store directory that is a symlink (here pointing outside the store, the case a resolved
            # path would have let fall through to `mkdir`): every write under it is refused with one
            # line, since mkstemp, os.replace and unlink all resolve a directory link; nothing lands in
            # the target and nothing of the target's is pruned.
            for write in (lambda: ur.make_store_dir(linked_dir), lambda: ur.write_json_atomically(linked_dir / "x.json", {}), lambda: ur.write_report(linked_dir / "r.md", "# r\n"), lambda: ur.prune_reports(linked_dir)):
                with self.assertRaises(ur.StateUnreadable) as refused:
                    write()
                self.assertEqual(str(refused.exception), ur.STORE_IS_SYMLINK_TEXT.format(path=linked_dir))
        self.assertEqual((target.read_text(), stat.S_IMODE(target.stat().st_mode), (store / ur.REPORTS_SUBDIR / "r.md.tmp").is_symlink(), (store / ur.REPORTS_SUBDIR / "r.md").read_text()), ("root's secret", 0o600, True, "# r\n"))
        self.assertEqual((str(caught.exception), (store / ur.LOCK_FILENAME).is_symlink()), (ur.LOCK_IS_SYMLINK_TEXT.format(path=store / ur.LOCK_FILENAME), True))
        self.assertEqual((stat.S_IMODE(elsewhere.stat().st_mode), linked_dir.is_symlink(), sorted(p.name for p in elsewhere.iterdir())), (0o700, True, ["20260101T000000Z.md"]))
        self.assertTrue({target.stat().st_ino, elsewhere.stat().st_ino}.isdisjoint(chowned))
        self.assertEqual(ur.probe_lock(store / ur.LOCK_FILENAME), (ur.EXIT_USAGE, ur.LOCK_IS_SYMLINK_TEXT.format(path=store / ur.LOCK_FILENAME)))
        # The store root itself a symlink: the run stops before a state file is read, through `main`
        # with the one line and the projects for the recovery `finish`, and the target stays empty.
        root_target = self.home / "root-target"
        root_target.mkdir()
        linked_root = self.home / "linked-root"
        linked_root.symlink_to(root_target)
        with mock.patch.dict(os.environ, {ur.STORE_HOME_ENV: str(linked_root)}), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
        self.assertEqual((out.getvalue(), err.getvalue().splitlines()[-1], sorted(p.name for p in root_target.iterdir())), ("", ur.STORE_IS_SYMLINK_TEXT.format(path=linked_root) + ur.EXIT_PROJECTS_FORMAT.format(projects=PROJECT, note=""), []))

    def test_api_disabled_project_is_empty_for_operations_too(self):
        ops, error = ur.list_operations("no-gke-project", SINCE, run=lambda argv, **kw: run_of(1, "", API_OFF_STDERR.format(project="no-gke-project", api="operations")))
        self.assertEqual((ops, error), ([], None))
        result, _ = self.collect(FakeFleet(api_off=["no-gke-project"]), scope_projects=f"{PROJECT},no-gke-project")
        self.assertEqual((result["failed_reads"], result["operations_unread"], result["projects"]), ([], [], [PROJECT, "no-gke-project"]))
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})[ur.LEDGER_PROJECTS_KEY], [PROJECT, "no-gke-project"])
        self.assertNotIn(ur.INFO_FAILED_READS, ur.render_report(result))

    def test_after_upgrade_run_that_waited_prints_nothing_when_already_reviewed(self):
        # The Sunday run recorded every operation; an after-upgrade wake that lands in the same minute
        # waits for the lock, then finds its operations reviewed and prints nothing.
        self.collect()
        lock_path = self.home / ur.LOCK_FILENAME
        held = ur.acquire_lock(lock_path)
        threading.Timer(0.02, held.close).start()
        with mock.patch.object(ur, "LOCK_POLL_INTERVAL", timedelta(seconds=0.01)), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                rc = ur.main(["--after-upgrade", "--project", PROJECT])
        self.assertEqual((rc, out.getvalue()), (0, ""))
        self.assertIn(ur.AFTER_UPGRADE_QUIET_LOG, err.getvalue())
        self.assertEqual(sorted(p.name for p in (self.home / ur.REPORTS_SUBDIR).iterdir()), ["20261008T180000Z.json", "20261008T180000Z.md", ur.LATEST_REPORT_LINK])

    def test_probe_lock_reports_free_or_held_and_touches_nothing(self):
        # `--probe-lock` tests the lock without taking it for any time and without writing: a store
        # with no lock file is free and stays untouched; a lock another process's flock holds is
        # reported with the holder line and exit 1; once released it is free again. It takes no
        # other mode flag.
        lock_path = self.home / ur.LOCK_FILENAME
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ur.main(["--probe-lock"]), 0)
        self.assertEqual(out.getvalue().strip(), ur.LOCK_PROBE_FREE_TEXT.format(path=lock_path))
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [])
        holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK_SCRIPT, str(lock_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--probe-lock"]), ur.EXIT_LOCK_HELD)
            self.assertEqual(out.getvalue().strip(), ur.lock_probe_held_line(lock_path))
            self.assertTrue(out.getvalue().startswith("another retrospective run holds"))
            self.assertEqual(sorted(p.name for p in self.home.iterdir()), [ur.LOCK_FILENAME])
        finally:
            holder.stdin.write("release\n")
            holder.stdin.flush()
            holder.wait(timeout=30)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ur.main(["--probe-lock"]), 0)
        self.assertEqual(out.getvalue().strip(), ur.LOCK_PROBE_FREE_TEXT.format(path=lock_path))
        # A pending reset is named on the line, free or held: the probe is what the SOP runs before
        # `start`, and the baseline runs without one.
        marker = self.home / ur.RESET_MARKER_FILENAME
        marker.write_text("{}")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ur.main(["--probe-lock"]), 0)
        self.assertEqual(out.getvalue().strip(), ur.LOCK_PROBE_RESET_PENDING_FORMAT.format(line=ur.LOCK_PROBE_FREE_TEXT.format(path=lock_path), marker=marker))
        held_by_us = ur.acquire_lock(lock_path)
        try:
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--probe-lock"]), ur.EXIT_LOCK_HELD)
            self.assertEqual(out.getvalue().strip(), ur.LOCK_PROBE_RESET_PENDING_FORMAT.format(line=ur.lock_probe_held_line(lock_path), marker=marker))
        finally:
            held_by_us.close()
        marker.unlink()
        for argv in (["--probe-lock", "--full", "--scope-projects", PROJECT], ["--probe-lock", "--after-upgrade"], ["--probe-lock", "--dry-run"], ["--probe-lock", "--reset-ledger"], ["--probe-lock", "--cluster", SEEDED],
                     # The profile modes are mode flags too: beside a single-mode flag, refused rather than one of the two dropped.
                     ["--probe-lock", "--slices", SEEDED], ["--probe-lock", "--cluster-review", SEEDED, "--slice-file", "-"], ["--probe-lock", "--merge-reviews", f"{SEEDED}=r.txt"], ["--probe-lock", "--slice-file", "-"]):
            with self.subTest(argv=argv):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(ur.main(argv), ur.EXIT_USAGE)
                self.assertIn(ur.PROBE_LOCK_WITH_OTHERS_TEXT, err.getvalue())
        # The reset is the same kind of flag: a run-mode flag beside it is refused rather than ignored,
        # before any lock or archive; --dry-run, --ledger and --guards are its own.
        for argv in (["--reset-ledger", "--full", "--scope-projects", PROJECT], ["--reset-ledger", "--after-upgrade"], ["--reset-ledger", "--cluster", SEEDED], ["--reset-ledger", "--since", "7"], ["--reset-ledger", "--manifest-file", str(self.home / "m.json")], ["--reset-ledger", "--no-report"], ["--reset-ledger", "--report", str(self.home / "r.md")],
                     ["--reset-ledger", "--slices", SEEDED], ["--reset-ledger", "--cluster-review", SEEDED, "--slice-file", "-"], ["--reset-ledger", "--merge-reviews", f"{SEEDED}=r.txt"], ["--reset-ledger", "--slice-file", "-"]):
            with self.subTest(argv=argv):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(ur.main(argv), ur.EXIT_USAGE)
                self.assertIn(ur.RESET_LEDGER_WITH_OTHERS_TEXT, err.getvalue())
        self.assertFalse((self.home / "m.json").exists())
        for argv in (["--reset-ledger", "--dry-run"], ["--reset-ledger", "--ledger", str(self.home / "elsewhere.json")]):
            with self.subTest(argv=argv), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(argv), 0)
            self.assertIn(ur.RESET_LEDGER_NOTHING_TEXT, out.getvalue())

    def test_lock_makes_a_second_run_exit_quietly(self):
        lock_path = self.home / ur.LOCK_FILENAME
        held = ur.acquire_lock(lock_path)
        self.assertIsNotNone(held)
        try:
            with mock.patch.object(ur, "LOCK_WAIT", timedelta(0)), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                    rc = ur.main(["--full", "--scope-projects", PROJECT])
            self.assertEqual(rc, 0)
            line = out.getvalue().strip()
            # The line ends with the projects the run resolved, which the SOP's recovery `finish` lists.
            self.assertTrue(line.startswith(ur.lock_held_line(lock_path, timedelta(0))), line)
            self.assertTrue(line.endswith(ur.EXIT_PROJECTS_FORMAT.format(projects=PROJECT, note="")), line)
            self.assertIn("another retrospective run holds", out.getvalue())
            self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
            self.assertFalse((self.home / ur.REPORTS_SUBDIR).exists())
            # The same exit on every route: the after-upgrade wake and the forced review print the
            # lock line, exit 0 and write nothing.
            for argv in (["--after-upgrade", "--project", PROJECT], ["--cluster", SEEDED, "--project", PROJECT]):
                with mock.patch.object(ur, "LOCK_WAIT", timedelta(0)), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                        self.assertEqual(ur.main(argv), 0, argv)
                line = out.getvalue().strip()
                self.assertTrue(line.startswith(ur.lock_held_line(lock_path, timedelta(0))), (argv, line))
                self.assertTrue(line.endswith(ur.EXIT_PROJECTS_FORMAT.format(projects=PROJECT, note="")), (argv, line))
                self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
                self.assertFalse((self.home / ur.REPORTS_SUBDIR).exists())
            # A dry run takes no lock and still prints its report.
            with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                    rc = ur.main(["--project", PROJECT, "--dry-run"])
            self.assertEqual(rc, 0)
            self.assertIn(ur.SECTION_ERRORS, out.getvalue())
        finally:
            held.close()
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), 0)
        self.assertTrue((self.home / ur.LEDGER_FILENAME).exists())

    def test_in_flight_operation_holds_the_cluster_back(self):
        ops = copy.deepcopy(OPERATIONS)
        running = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"])
        running["status"], running["endTime"] = "RUNNING", None
        result, fleet = self.collect(FakeFleet(operations=ops))
        self.assertEqual([r["cluster"] for r in result["reviews"]], [GEMMA])
        self.assertEqual([(u["cluster"], u["operation"]["type"], u["operation"]["target"]) for u in result["upgrading"]], [(SEEDED, "UPGRADE_NODES", "pinned-inference-pool")])
        self.assertFalse(any(c[0] == "kubectl" and "seeded-a" in (c[-1] if False else " ".join(c)) for c in fleet.calls))
        self.assertFalse(any("seeded-a" in c for c in fleet.calls if "get-credentials" in c))
        self.assertEqual({g["cluster"] for g in result["guards"]}, {GEMMA})
        self.assertNotIn(SEEDED, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        report = ur.render_report(result)
        self.assertIn(f"{ur.INFO_UPGRADING}\n\n- {SEEDED}: upgrading now (UPGRADE_NODES pinned-inference-pool since 2026-10-08T04:20:35Z); reviewed on the next run", report)
        # Once it ends inside the window the cluster is reviewed as new.
        running["status"], running["endTime"] = "DONE", "2026-10-08T05:24:10Z"
        again, _ = self.collect(FakeFleet(operations=ops))
        self.assertIn(SEEDED, [r["cluster"] for r in again["reviews"]])

    def test_an_upgrading_cluster_keeps_its_guards_and_raises_no_stale_warning(self):
        # Run 1 writes failure guards on seeded-a; run 2 finds its pool upgrade still running.
        first, _ = self.collect()
        self.assertTrue(any(g["cluster"] == SEEDED and g["kind"] == ur.GUARD_KIND_FAILURE for g in first["guards"]))
        ops = copy.deepcopy(OPERATIONS)
        running = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"])
        running["status"], running["endTime"] = "RUNNING", None
        second, _ = self.collect(FakeFleet(operations=ops))
        self.assertEqual([u["cluster"] for u in second["upgrading"]], [SEEDED])
        stale = [w for w in second["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD]
        self.assertEqual([w["cluster"] for w in stale], [])
        self.assertTrue(any(g["cluster"] == SEEDED and g["kind"] == ur.GUARD_KIND_FAILURE for g in second["guards"]))
        self.assertNotIn(SEEDED, ur.render_report(second).split(ur.SECTION_INFO)[0])

    def test_only_terminal_operations_ending_in_the_window_count(self):
        ops = copy.deepcopy(ops_for("seeded-a"))
        ops[0]["endTime"] = "2026-09-01T00:00:00Z"  # the master upgrade ended before the window
        ops[0]["startTime"] = "2026-08-31T23:00:00Z"
        selected, _, upgrading = ur.select_clusters([cluster_doc("seeded-a")], ur.empty_ledger(), ops, since=SINCE, forced=set())
        self.assertEqual(upgrading, [])
        self.assertEqual([ur.operation_summary(o)["target"] for o in selected[0].operations], ["default-pool", "idle-batch-pool", "pinned-inference-pool"])

    def test_deleted_cluster_drops_its_ledger_entry_and_guards(self):
        self.collect()
        result, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a")]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(result["removed_clusters"], [GEMMA])
        self.assertNotIn(GEMMA, {g["cluster"] for g in result["guards"]})
        self.assertNotIn(GEMMA, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        self.assertIn(f"{ur.INFO_REMOVED}\n\n- {GEMMA}: no longer listed", ur.render_report(result))
        self.assertEqual([i for i in result["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD], [])
        # A listing that failed is the project's gap: the run stays full and drops nothing.
        self.collect()
        kept, _ = self.collect(FakeFleet(list_rc=1), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(kept["removed_clusters"], [])
        self.assertFalse(kept["scoped"])
        self.assertIn(GEMMA, {g["cluster"] for g in kept["guards"]})
        self.assertIn(f"{GEMMA}: its project's listing failed (clusters list rc=1: PERMISSION_DENIED); ledger entry and guards kept unchanged", kept["failed_reads"])

    def test_review_boundary_survives_a_raise_in_its_own_fallback_inputs(self):
        def boom(*args, **kwargs):
            raise RuntimeError("planted")

        with mock.patch.object(ur, "collect_symptoms", boom), mock.patch.object(ur, "what_happened", boom):
            result, _ = self.collect()
        failed = [r for r in result["reviews"] if not r["reviewed"]]
        self.assertEqual(len(failed), 2)
        self.assertTrue(all(r["what_happened"]["status"] in (ur.STATUS_NEW, ur.STATUS_UPGRADED, ur.STATUS_FORCED) and r["what_happened"]["operations"] == [] for r in failed))
        self.assertTrue(all(any(e.startswith("review failed: RuntimeError('planted')") for e in r["read_errors"]) for r in failed))
        self.assertIn(ur.SECTION_INFO, ur.render_report(result))
        with mock.patch.object(ur, "collect_symptoms", boom), mock.patch.object(ur, "next_upgrade", boom):
            result, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        failed = [r for r in result["reviews"] if not r["reviewed"]]
        self.assertTrue(failed)
        self.assertTrue(all(r["next_upgrade"]["window"] == ur.NO_WINDOW_TEXT and r["next_upgrade"]["target"] is None for r in failed))
        ur.render_report(result)
        # A window the parser rejects on a cluster that is otherwise read in full loses the
        # next-upgrade line, not the review: reviewed, with the error under its read errors.
        with mock.patch.object(ur, "next_upgrade", boom):
            reviewed, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertTrue(all(r["reviewed"] for r in reviewed["reviews"]))
        self.assertTrue(all(r["read_errors"] == [f"{ur.NEXT_UPGRADE_ERROR_PREFIX}RuntimeError('planted')"] and r["next_upgrade"]["window"] == ur.NO_WINDOW_TEXT for r in reviewed["reviews"]))
        # And on an unchanged cluster, where no review boundary stands: the run still writes, the
        # row carries the bare line and Info names the failure.
        with mock.patch.object(ur, "next_upgrade", boom):
            later, _ = self.collect(now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([u["cluster"] for u in later["unchanged"]], [GEMMA, SEEDED])
        self.assertTrue(all(u["next_upgrade"] == ur._bare_next_upgrade() for u in later["unchanged"]))
        self.assertIn(f"{SEEDED}: {ur.NEXT_UPGRADE_ERROR_PREFIX}RuntimeError('planted')", later["failed_reads"])
        self.assertIn(ur.INFO_UNCHANGED, ur.render_report(later))
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["updated_at"], "2026-10-17T18:00:00Z")

    def test_malformed_pod_is_a_failed_read_not_a_crash(self):
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + ["garbage", {"metadata": None, "spec": 3}]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            result, _ = self.collect()
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertFalse(seeded["reviewed"])
        self.assertTrue(any(e.startswith("review failed:") for e in seeded["read_errors"]))
        self.assertTrue(any(r["cluster"] == GEMMA and r["reviewed"] for r in result["reviews"]))
        self.assertIn(f"- {SEEDED}: review failed:", ur.render_report(result))

    def test_recheck_clears_a_guard_whose_finding_is_gone(self):
        first, _ = self.collect()
        seeded_guards = [g for g in first["guards"] if g["cluster"] == SEEDED]
        self.assertTrue(seeded_guards)
        # Unchanged, still broken: every guard refreshed, none cleared, no stale Warning.
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        second, fleet = self.collect(now=later)
        self.assertEqual(second["reviews"], [])
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual((recheck["guards"], recheck["cleared"]), (len(seeded_guards), []))
        self.assertTrue(all(g["last_seen"] == "2026-10-15T18:00:00Z" for g in second["guards"] if g["cluster"] == SEEDED))
        self.assertEqual([i for i in second["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD], [])
        self.assertIn(f"{ur.INFO_RECHECKED}\n\n- {GEMMA}: re-checked for", ur.render_report(second))
        read_kinds = {c[2] for c in fleet.calls if c[0] == "kubectl"}
        self.assertNotIn("events", read_kinds)
        # The operator fixes payments-api, inventory-api (the unclassified guard) and the registry
        # image: those guards clear, the rest stay.
        fixed_pods = [p for p in READS["seeded-a"]["pods"] if "payments-api" not in p["metadata"]["name"] and "inventory-api" not in p["metadata"]["name"]]
        fixed_workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        for w in fixed_workloads:
            if w["metadata"]["name"] == "legacy-registry-pull":
                w["spec"]["template"]["spec"]["containers"][0]["image"] = "registry.k8s.io/pause:3.9"
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": fixed_pods, "workloads": fixed_workloads}}):
            third, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in third["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual(sorted(recheck["cleared"]), sorted([ur.guard_id(SEEDED, 14, PAYMENTS), ur.guard_id(SEEDED, None, "seeded-stall/Deployment/inventory-api"), ur.guard_id(SEEDED, 20, "seeded-shapes/Deployment/legacy-registry-pull", ur.GUARD_KIND_RISK)]))
        self.assertIn(f"- {SEEDED}: re-checked for {len(seeded_guards)} guard(s): 3 cleared", ur.render_report(third))
        remaining = {g["id"] for g in third["guards"] if g["cluster"] == SEEDED}
        self.assertEqual(len(remaining), len(seeded_guards) - 3)
        self.assertIn(ur.guard_id(SEEDED, 1, "seeded-capacity/PodDisruptionBudget/inference-server"), remaining)
        # A re-check whose read fails clears nothing, holds every guard that needed the read, and
        # says so; the held guards keep their review count.
        fourth, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in fourth["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual((recheck["cleared"], recheck["failed_reads"]), ([], ["pods"]))
        self.assertTrue(recheck["errors"])
        self.assertEqual(recheck["held"].get(ur.guard_id(SEEDED, 2, INFERENCE)), ["pods"])
        # The budget's keep rule reads pdbs, which answered: still at zero, refreshed.
        self.assertIn(ur.guard_id(SEEDED, 1, "seeded-capacity/PodDisruptionBudget/inference-server"), recheck["refreshed"])
        self.assertEqual(next(g for g in fourth["guards"] if g["id"] == ur.guard_id(SEEDED, 2, INFERENCE))["reviews"], 3)
        self.assertIn(ur.RECHECK_HELD_FORMAT.format(count=len(recheck["held"])), ur.render_report(fourth))

    def test_event_only_guard_is_rechecked_through_events(self):
        # An attach failure on a pod of the healthy checkout-gateway: an event-only guard. The
        # re-check adds the events read: refreshed while an event still names the object, held when
        # that read fails, cleared when the events read is empty and the pods read shows it healthy.
        checkout = "seeded-reliability/Deployment/checkout-gateway"
        attach = event("FailedAttachVolume", "AttachVolume.Attach failed for volume pv-1", name="checkout-gateway-568bd768b4-zzzzz", namespace="seeded-reliability")
        with_event = {**READS["seeded-a"], "events": READS["seeded-a"]["events"] + [attach]}
        with mock.patch.dict(READS, {"seeded-a": with_event}):
            first, _ = self.collect()
        gid = ur.guard_id(SEEDED, 19, checkout)
        guard = next(g for g in first["guards"] if g["id"] == gid)
        self.assertEqual((guard["source"], guard["check"], guard["reviews"]), (ur.GUARD_SOURCE_EVENT, ur.CHECK_SYMPTOM_TENTATIVE, 1))
        # A guard a pod also showed is not event-only.
        self.assertEqual(next(g for g in first["guards"] if g["id"] == ur.guard_id(SEEDED, 2, INFERENCE))["source"], ur.CATEGORY_PENDING)
        # Unchanged, the event still in the API server's hour: the re-check reads events and refreshes.
        with mock.patch.dict(READS, {"seeded-a": with_event}):
            second, fleet = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertIn("events", {c[2] for c in fleet.calls if c[0] == "kubectl"})
        self.assertIn(gid, recheck["refreshed"])
        self.assertEqual((recheck["cleared"], recheck["held"]), ([], {}))
        self.assertEqual(next(g for g in second["guards"] if g["id"] == gid)["reviews"], 2)
        self.assertEqual([i for i in second["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD], [])
        # The events read fails: held as it stands, no review counted, the read a limitation.
        with mock.patch.dict(READS, {"seeded-a": with_event}):
            third, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "events")]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in third["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual((recheck["held"].get(gid), recheck["failed_reads"]), (["events"], ["events"]))
        self.assertNotIn(gid, recheck["cleared"] + recheck["refreshed"])
        self.assertEqual(next(g for g in third["guards"] if g["id"] == gid)["reviews"], 2)
        self.assertIn(f"- {SEEDED}: re-checked for {recheck['guards']} guard(s): 0 cleared; {ur.RECHECK_HELD_FORMAT.format(count=1)}", ur.render_report(third))
        self.assertIn("cluster re-checked this run but the read failed (events:", ur.render_report(third))
        # The event gone and the pods healthy: both reads answer, neither names it, cleared.
        fourth, _ = self.collect(now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in fourth["rechecks"] if r["cluster"] == SEEDED]
        self.assertIn(gid, recheck["cleared"])
        self.assertNotIn(gid, {g["id"] for g in fourth["guards"]})

    def test_stale_guard_on_a_partially_read_cluster_says_so(self):
        self.collect()
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        second, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=later, cluster=[SEEDED])
        stale = [i for i in second["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD and i["cluster"] == SEEDED]
        self.assertTrue(stale)
        self.assertTrue(all(i["partial"] == ["pods"] for i in stale))
        report = ur.render_report(second)
        self.assertEqual(report.count(ur.STALE_PARTIAL_TEXT.format(failed="pods")), len(stale))
        # gemma is outside this scoped run: no stale incident for it at all.
        self.assertEqual([i for i in second["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD and i["cluster"] == GEMMA], [])

    def test_all_core_reads_failing_drops_no_guard_and_renders_no_block(self):
        first, _ = self.collect()
        before = {g["id"] for g in first["guards"] if g["cluster"] == SEEDED}
        self.assertTrue(any("#risk#19#" in gid for gid in before))
        core_fail = [("seeded-a", r) for r in ur.CORE_READS]
        second, _ = self.collect(FakeFleet(kubectl_fail=core_fail), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        self.assertEqual({g["id"] for g in second["guards"] if g["cluster"] == SEEDED}, before)
        review = second["reviews"][0]
        self.assertEqual(review["answered"], [])
        self.assertEqual(second["sections"]["info"]["clean"], [])
        self.assertNotIn(f"### {SEEDED} —", ur.render_report(second).split(ur.SECTION_INFO)[1])

    def test_recheck_refresh_skips_pods_still_starting(self):
        self.collect()
        young = pod("fresh", namespace="seeded-debug", statuses=[{"name": "c0", "state": {"waiting": {"reason": "ContainerCreating"}}, "restartCount": 0}])
        young["status"]["startTime"] = "2026-10-15T17:55:00Z"
        young["metadata"]["creationTimestamp"] = "2026-10-15T17:55:00Z"
        young["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-15T17:55:00Z"}]
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [young]}}):
            second, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertFalse(any("fresh" in key for key in recheck["symptom_baseline"]), recheck["symptom_baseline"])
        self.assertFalse(any("fresh" in key for key in ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]["symptoms"]))

    def test_terminating_pods_are_listed_under_info_not_graded(self):
        # A pod caught mid-termination (deletionTimestamp set; Running, not Ready for seconds, its
        # container stopped by SIGTERM) is not a symptom: it is listed under Info as the starting and
        # gated pods are, files no unclassified Warning and no guard, and the API-set evidence skips it.
        leaving = pod("leaving", namespace="seeded-debug", statuses=[{"name": "c0", "ready": False, "restartCount": 0, "state": {"terminated": {"reason": "Error", "exitCode": 143, "finishedAt": "2026-10-08T17:59:50Z"}}}])
        leaving["metadata"]["deletionTimestamp"] = "2026-10-08T17:59:45Z"
        leaving["status"]["startTime"] = "2026-10-01T00:00:00Z"
        leaving["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T17:59:50Z"}]
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [leaving]}}):
            result, _ = self.collect()
        review = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual(review["terminating"], ["seeded-debug/leaving"])
        self.assertNotIn("seeded-debug/leaving", json.dumps([s.get("pods") for s in review["what_failed"]]))
        self.assertFalse(any(g["object"].endswith("/leaving") for g in result["guards"]))
        self.assertNotIn("seeded-debug/Pod/leaving", review["failing_objects"])
        block = ur.render_report(result).split(ur.SECTION_INFO)[1].split(f"### {SEEDED}")[1].split("### ")[0]
        self.assertIn(ur.TERMINATING_TEXT.format(count=1, pods="seeded-debug/leaving"), block)

    def test_gated_pods_are_listed_under_info_not_graded(self):
        queued = pod("queued", namespace="seeded-debug", phase="Pending", statuses=[])
        queued["metadata"]["creationTimestamp"] = "2026-10-01T00:00:00Z"
        queued["status"]["conditions"] = [{"type": "PodScheduled", "status": "False", "reason": "SchedulingGated", "message": "Scheduling is blocked due to non-empty scheduling gates"}]
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [queued]}}):
            result, _ = self.collect()
        review = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual(review["gated"], ["seeded-debug/queued"])
        self.assertNotIn("seeded-debug/queued", json.dumps([s.get("pods") for s in review["what_failed"]]))
        self.assertFalse(any(g["object"].endswith("/queued") for g in result["guards"]))
        block = ur.render_report(result).split(ur.SECTION_INFO)[1].split(f"### {SEEDED}")[1].split("### ")[0]
        self.assertIn(ur.GATED_TEXT.format(count=1, pods="seeded-debug/queued"), block)

    def test_recheck_for_risk_guards_reads_nodes(self):
        # An entry-14 risk guard's pool exposure comes from the node list: the guard's recorded reads
        # carry `nodes`, a scoped re-check (refreshing nothing) reads them, and the guard is refreshed.
        self.assertIn("nodes", ur.SHAPE_READS_BY_ENTRY[ur.ENTRY_CGROUP_V2])
        self.collect()
        jvm = "seeded-shapes/Deployment/cgroup-blind-jvm"
        [guard] = [g for g in ur.load_json(self.home / ur.GUARDS_FILENAME, {})["guards"] if g["id"] == ur.guard_id(SEEDED, 14, jvm, ur.GUARD_KIND_RISK)]
        self.assertIn("nodes", guard["reads"])
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, {"version": ur.GUARDS_VERSION, "updated_at": "2026-10-08T18:00:00Z", "guards": [guard]})
        second, fleet = self.collect(now=later, since="30")
        self.assertEqual(second["reviews"], [])
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual((recheck["refreshed"], recheck["cleared"]), ([guard["id"]], []))
        self.assertIn("nodes", {c[2] for c in fleet.calls if c[0] == "kubectl"})
        # A guard whose recorded reads omit nodes is re-checked without them: the regression this
        # test exists for is the recorded reads, which come from SHAPE_READS_BY_ENTRY.
        without = {**guard, "reads": [r for r in guard["reads"] if r != "nodes"]}
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, {"version": ur.GUARDS_VERSION, "updated_at": "2026-10-08T18:00:00Z", "guards": [without]})
        third, fleet = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), since="30")
        self.assertNotIn("nodes", {c[2] for c in fleet.calls if c[0] == "kubectl"})

    def test_an_entry_7_guard_is_held_when_the_readiness_module_does_not_import(self):
        # The re-check grades the webhook configurations with the readiness module too. When it does
        # not import, the webhooks read counts as failed: the entry-7 guard is held, not cleared, and
        # the run is not partial for it.
        planted = {**READS["seeded-a"], "webhooks": READS["seeded-a"]["webhooks"] + [PLANTED_FAIL_CLOSED_GATE]}
        with mock.patch.dict(READS, {"seeded-a": planted}):
            first, _ = self.collect()
            [guard] = [g for g in first["guards"] if g["cluster"] == SEEDED and g["entry"] == ur.ENTRY_WEBHOOK]
            with mock.patch("collect._upgrade_readiness", side_effect=ImportError("No module named 'upgrade_readiness'")):
                second, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), manifest_file=str(self.home / "manifest.json"))
        self.assertEqual(second["reviews"], [])
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual((recheck["held"].get(guard["id"]), recheck["failed_reads"], recheck["cleared"]), (["webhooks"], ["webhooks"], []))
        self.assertIn(guard["id"], {g["id"] for g in second["guards"]})
        self.assertFalse(second["manifest"]["partial"])

    def test_not_ready_node_after_a_pool_operation_is_an_error(self):
        nodes = copy.deepcopy(READS["seeded-a"]["nodes"])
        broken = next(n for n in nodes if n["metadata"]["labels"]["cloud.google.com/gke-nodepool"] == "idle-batch-pool")
        for cond in broken["status"]["conditions"]:
            if cond["type"] == "Ready":
                cond["status"] = "False"
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "nodes": nodes}}):
            result, _ = self.collect()
        node_incident = next(i for i in result["sections"]["errors"] if i["object"].startswith("Node/"))
        self.assertEqual((node_incident["entries"], node_incident["system"]), ("17", True))
        self.assertIn(f"### 17 — {SEEDED} — `Node/{broken['metadata']['name']}` (system)", ur.render_report(result).split(ur.SECTION_WARNINGS)[0])

    def test_merge_carries_a_guard_source_forward(self):
        gid = ur.guard_id(SEEDED, 19, INFERENCE)
        seen = "2026-10-08T18:00:00Z"
        old = {"id": gid, "kind": "failure", "cluster": SEEDED, "entry": 19, "object": INFERENCE, "source": "event", "reads": list(ur.FAILURE_GUARD_READS), "title": "t", "confidence": "medium", "evidence": "e", "first_seen": seen, "last_seen": seen}
        fresh = {**old, "source": "pending", "evidence": "pod"}
        merged = ur.merge_guards({"version": 1, "guards": [old]}, [fresh], {SEEDED}, "2026-10-15T18:00:00Z")
        self.assertEqual(merged["guards"][0]["source"], "pending")

    def test_checked_list_omits_checks_whose_reads_failed(self):
        clean_reads = {**READS["seeded-a"], "pods": [], "events": [], "pdbs": [], "workloads": [], "storage": []}
        with mock.patch.dict(READS, {"seeded-a": clean_reads}):
            result, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "storage"), ("seeded-a", "webhooks")]), cluster=[SEEDED])
        block = ur.render_report(result).split(f"### {SEEDED}")[1]
        risks = next(line for line in block.splitlines() if line.startswith(ur.PART_RISKS))
        checked, _, skipped = risks.partition(ur.NOT_CHECKED_TEXT)
        self.assertNotIn("(19)", checked)
        self.assertNotIn("(7)", checked)
        self.assertIn("(19)", skipped)
        self.assertIn("(7)", skipped)
        self.assertIn("(12)", checked)

    def test_stale_guard_wording_for_rechecked_clusters(self):
        reads = {**READS["seeded-a"], "events": READS["seeded-a"]["events"] + [event("FailedAttachVolume", "AttachVolume.Attach failed for volume pv-1", name="inference-server-778b78fdb8-zzzzz", namespace="seeded-capacity")]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            self.collect()
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        # The event is gone but inference-server's pods still fail: the event guard is refreshed
        # through its object, so nothing is stale on a re-checked cluster whose reads answered.
        second, _ = self.collect(now=later)
        report = ur.render_report(second)
        self.assertEqual([i for i in second["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD], [])
        self.assertNotIn("cluster not reviewed this run", report)
        third, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        report = ur.render_report(third)
        self.assertIn("cluster re-checked this run but the read failed (pods:", report)
        self.assertNotIn("cluster not reviewed this run", report)

    def test_dry_run_never_moves_a_state_file(self):
        (self.home / ur.LEDGER_FILENAME).write_text("{not json")
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                rc = ur.main(["--project", PROJECT, "--dry-run"])
        self.assertEqual(rc, ur.EXIT_USAGE)
        self.assertEqual((self.home / ur.LEDGER_FILENAME).read_text(), "{not json")
        self.assertEqual(list(self.home.glob("*.unreadable-*")), [])
        self.assertIn("a dry run moves nothing", err.getvalue())

    def test_symptom_baseline_marks_since_and_demotes_pre_existing_symptoms(self):
        first, _ = self.collect()
        seeded = next(r for r in first["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual({s["since"] for s in seeded["what_failed"]}, {ur.SINCE_FIRST_SEEN})
        self.assertIn("Symptom baseline recorded: 4 symptom(s), 4 first seen.", ur.render_report(first))
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertIn(f"{INFERENCE}|pending|Unschedulable", ledger["clusters"][SEEDED]["symptoms"])
        self.assertFalse(any("Insufficient" in k for k in ledger["clusters"][SEEDED]["symptoms"]))
        # The cluster upgrades; the same symptoms are still there, plus a new one.
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        # A new symptom with no pool gate: a webhook rejection on payments-api's ReplicaSet.
        reads = {**READS["seeded-a"], "events": READS["seeded-a"]["events"] + [event("FailedCreate", 'failed calling webhook "gate.example.io"', kind="ReplicaSet", name="payments-api-79b77b8c67", namespace="seeded-debug", last="2026-10-15T12:00:00Z")]}
        master = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_MASTER" and "/clusters/seeded-a" in o["targetLink"]))
        master.update(name="operation-second-master", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:10:00Z")
        with mock.patch.dict(READS, {"seeded-a": reads}):
            second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [master]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        review = next(r for r in second["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual(review["what_happened"]["status"], ur.STATUS_UPGRADED)
        since = {s["object"]: s["since"] for s in review["what_failed"]}
        self.assertEqual(since[INFERENCE], ur.SINCE_BEFORE)
        self.assertEqual(since[PAYMENTS], ur.SINCE_NEW)
        inference = next(i for i in second["sections"]["warnings"] if i["object"] == INFERENCE)
        self.assertTrue(inference["predates_upgrade"])
        self.assertNotIn(INFERENCE, [i["object"] for i in second["sections"]["errors"]])
        self.assertIn(PAYMENTS, [i["object"] for i in second["sections"]["errors"]])
        report = ur.render_report(second)
        self.assertIn(f"| Unschedulable | {ur.SINCE_BEFORE} | 2. No spare capacity", report)
        self.assertIn(ur.PREDATES_UPGRADE_TEXT, report)

    def test_full_run_records_and_changes_the_fleet_set(self):
        first, _ = self.collect()
        self.assertFalse(first["scoped"])
        self.assertEqual(first["fleet"], [PROJECT])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})[ur.LEDGER_PROJECTS_KEY], [PROJECT])
        # A project joins: the fleet grows; its listing is empty here.
        grown, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), scope_projects=f"{PROJECT},other-project")
        self.assertEqual(grown["fleet"], [PROJECT, "other-project"])
        # A project leaves: its clusters and guards go with it.
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        ledger["clusters"]["other-project/us-central1-a/elsewhere"] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        shrunk, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(shrunk["fleet"], [PROJECT])
        self.assertEqual(shrunk["removed_clusters"], ["other-project/us-central1-a/elsewhere"])
        self.assertNotIn("other-project/us-central1-a/elsewhere", ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])

    def test_scoped_run_never_adds_to_the_fleet(self):
        # No --full (discovery, no --project): scoped, nothing recorded, every cluster outside the (empty) fleet.
        result, _ = self.collect(project=None, full=False)
        self.assertTrue(result["scoped"])
        self.assertIn(ur.NOT_FULL_TEXT, result["scope_reason"])
        self.assertEqual(result["outside_fleet"], [GEMMA, SEEDED])
        self.assertEqual(result["guards"], [])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        # Outside the fleet: no versions, no symptom set, no guards; only the operations reviewed, so
        # the after-upgrade route does not meet the same operation as new on every wake.
        self.assertEqual(ledger[ur.LEDGER_PROJECTS_KEY], [])
        self.assertEqual({k: set(v) for k, v in ledger["clusters"].items()}, {GEMMA: {ur.LEDGER_OPERATIONS_KEY}, SEEDED: {ur.LEDGER_OPERATIONS_KEY}})
        self.assertEqual([o["route"] for o in ledger["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY]], [ur.ROUTE_SCOPED] * 4)
        self.assertIn(f"### {SEEDED} — 4 incident(s) above; {ur.OUTSIDE_FLEET_TEXT}", ur.render_report(result))
        self.assertTrue(Path(result["report_path"]).name.endswith("-scoped.md"))
        self.assertFalse((self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK).exists())
        # After a full run of one project, a scoped --cluster run on a cluster of another project records nothing for it.
        self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        twin = cluster_doc("seeded-a")
        twin["project"] = "other-project"
        other_key = f"other-project/{LOCATION}/seeded-a"
        scoped, _ = self.collect(FakeFleet(clusters=[twin]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), scope_projects=None, project="other-project", cluster=[other_key])
        self.assertEqual(scoped["outside_fleet"], [other_key])
        self.assertNotIn(other_key, {g["cluster"] for g in scoped["guards"]})
        self.assertEqual(set(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][other_key]), {ur.LEDGER_OPERATIONS_KEY})
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})[ur.LEDGER_PROJECTS_KEY], [PROJECT])
        # The next full run prunes the entry with its project.
        self.collect(now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc))
        self.assertNotIn(other_key, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])

    def test_full_run_refreshes_every_fleet_cluster_symptom_set(self):
        self.collect()
        healthy = {**READS["seeded-a"], "pods": [p for p in READS["seeded-a"]["pods"] if "payments-api" not in p["metadata"]["name"]]}
        with mock.patch.dict(READS, {"seeded-a": healthy}):
            second, fleet = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(second["reviews"], [])
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertIsNotNone(recheck["symptom_baseline"])
        self.assertNotIn(f"{PAYMENTS}|not-ready|CrashLoopBackOff", recheck["symptom_baseline"])
        entry = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]
        self.assertEqual((entry["symptoms_refreshed"], entry["last_run"]), ("2026-10-15T18:00:00Z", "2026-10-08T18:00:00Z"))
        self.assertNotIn(f"{PAYMENTS}|not-ready|CrashLoopBackOff", entry["symptoms"])
        self.assertIn("symptom set refreshed", ur.render_report(second))
        kinds = {c[2] for c in fleet.calls if c[0] == "kubectl"}
        self.assertTrue({"pods", "nodes", "replicasets,jobs"} <= kinds)
        self.assertNotIn("events", kinds)
        # A scoped run refreshes nothing.
        third, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), since="30")
        self.assertTrue(all(r["symptom_baseline"] is None for r in third["rechecks"]))

    def test_onset_before_the_first_operation_is_a_warning_on_a_first_run(self):
        reads = copy.deepcopy(READS["seeded-a"])
        for p in reads["pods"]:
            if p["metadata"]["name"].startswith("inference-server") and p["status"]["phase"] == "Pending":
                for cond in p["status"]["conditions"]:
                    if cond["type"] == "PodScheduled":
                        cond["lastTransitionTime"] = "2026-10-01T00:00:00Z"
        with mock.patch.dict(READS, {"seeded-a": reads}):
            result, _ = self.collect()
        inference = next(i for i in result["sections"]["warnings"] if i["object"] == INFERENCE)
        self.assertTrue(inference["predates_upgrade"])
        self.assertIn(ur.FIRST_RUN_GRADING_TEXT, ur.render_report(result))

    def test_since_is_a_hand_run_that_widens_and_advances_nothing(self):
        self.collect()
        before = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        result, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), since="30", cluster=[SEEDED])
        self.assertTrue(result["scoped"])
        self.assertIn("--since widens the window by hand", result["scope_reason"])
        review = result["reviews"][0]
        self.assertEqual(review["what_happened"]["window_start"], "2026-09-15T18:00:00Z")
        self.assertEqual(len(review["what_happened"]["operations"]), 4)
        after = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(after["clusters"][SEEDED]["last_run"], before["clusters"][SEEDED]["last_run"])
        self.assertEqual(after["clusters"][SEEDED]["symptoms"], before["clusters"][SEEDED]["symptoms"])

    def test_after_upgrade_reviews_a_settled_unreviewed_operation_once(self):
        self.collect()  # Sunday: the full run records the operations it reviewed
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        recorded = ledger["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY]
        self.assertEqual([(o["route"], o["reviewed_at"]) for o in recorded], [(ur.ROUTE_FULL, "2026-10-08T18:00:00Z")] * 4)
        self.assertEqual({o["id"] for o in recorded}, {o["name"] for o in ops_for("seeded-a")})
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        # Nothing new since: the after-upgrade run reads no cluster, prints nothing, writes nothing.
        quiet, fleet = self.collect(now=later, full=False, after_upgrade=True)
        self.assertEqual((quiet["quiet"], quiet["report"], quiet["reviews"], quiet["scoped"]), (True, "", [], True))
        self.assertFalse(any("get-credentials" in " ".join(c) or c[0] == "kubectl" for c in fleet.calls))
        self.assertEqual(sorted(p.name for p in (self.home / ur.REPORTS_SUBDIR).iterdir()), ["20261008T180000Z.json", "20261008T180000Z.md", ur.LATEST_REPORT_LINK])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["updated_at"], "2026-10-08T18:00:00Z")
        # A pool upgrade on seeded-a that ended thirty minutes ago: selected by the operation alone,
        # reviewed as a scoped run; gemma, with nothing new, is neither read nor listed.
        fresh = copy.deepcopy(next(o for o in ops_for("seeded-a") if "pinned-inference-pool" in o["targetLink"]))
        fresh.update(name="operation-after-1", startTime="2026-10-15T17:00:00Z", endTime="2026-10-15T17:30:00Z")
        result, fleet = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=later, full=False, after_upgrade=True)
        self.assertEqual([(r["cluster"], r["what_happened"]["status"]) for r in result["reviews"]], [(SEEDED, "upgraded")])
        self.assertEqual(result["reviews"][0]["what_happened"]["reasons"], [ur.AFTER_UPGRADE_REASON_FORMAT.format(count=1, floor="2026-10-15T17:45:00Z")])
        self.assertEqual([op["name"] for op in result["reviews"][0]["what_happened"]["operations"]], ["operation-after-1"])
        self.assertEqual((result["scoped"], result["after_upgrade"], result["scope_reason"], result["unchanged"]), (True, True, ur.AFTER_UPGRADE_SCOPE_TEXT, []))
        self.assertFalse(any("gemma" in " ".join(c) for c in fleet.calls if "get-credentials" in c))
        self.assertTrue(Path(result["report_path"]).name.endswith("-scoped.md"))
        self.assertEqual(os.readlink(self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK), "20261008T180000Z.md")
        self.assertIn(ur.INFO_SCOPED.format(reason=ur.AFTER_UPGRADE_SCOPE_TEXT), ur.render_report(result))
        # The ledger: the operation reviewed, by the after-upgrade route; versions, last_run and the
        # symptom set stay the full run's.
        after = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual({k: after["clusters"][SEEDED][k] for k in ("control_plane", "node_pools", "last_run", "symptoms")}, {k: ledger["clusters"][SEEDED][k] for k in ("control_plane", "node_pools", "last_run", "symptoms")})
        self.assertEqual([(o["id"], o["route"], o["reviewed_at"], o["end"]) for o in after["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY] if o["route"] != ur.ROUTE_FULL], [("operation-after-1", ur.ROUTE_AFTER_UPGRADE, "2026-10-15T18:00:00Z", "2026-10-15T17:30:00Z")])
        self.assertEqual(after["clusters"][GEMMA], ledger["clusters"][GEMMA])
        # A second wake for the same operation: nothing new, nothing printed.
        again, _ = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=later + timedelta(minutes=15), full=False, after_upgrade=True)
        self.assertTrue(again["quiet"])
        # The next full run still selects the cluster on the operation's end time, refreshes its
        # baseline, and reports the operation as already reviewed by the after-upgrade route.
        full, _ = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=datetime(2026, 10, 18, 18, 0, tzinfo=timezone.utc))
        seeded = next(r for r in full["reviews"] if r["cluster"] == SEEDED)
        [op] = seeded["what_happened"]["operations"]
        self.assertEqual(op["already_reviewed"], {"route": ur.ROUTE_AFTER_UPGRADE, "at": "2026-10-15T18:00:00Z"})
        self.assertIn("| DONE; " + ur.ALREADY_REVIEWED_FORMAT.format(route=ur.ROUTE_AFTER_UPGRADE, at="2026-10-15T18:00:00Z") + " |", ur.render_report(full))
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]["last_run"], "2026-10-18T18:00:00Z")

    def test_after_upgrade_without_a_full_run_says_no_baseline_and_writes_nothing(self):
        # No full run has recorded the fleet: the route has nothing to diff against. One line, exit
        # 0, nothing read, nothing written.
        result, fleet = self.collect(full=False, after_upgrade=True)
        self.assertEqual((result["quiet"], result["no_baseline"], result["report"]), (True, True, ur.NO_BASELINE_TEXT + "\n"))
        self.assertEqual(fleet.calls, [])
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [])
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                rc = ur.main(["--after-upgrade", "--project", PROJECT])
        self.assertEqual((rc, out.getvalue()), (0, ur.NO_BASELINE_TEXT + "\n"))
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [ur.LOCK_FILENAME])

    def test_after_upgrade_wake_outside_the_fleet_reviews_an_operation_once(self):
        # The fleet records one project; a wake over another (a project that joined between two
        # Sunday runs) reviews the settled operations once, records them for the cluster, and the
        # next wake is quiet.
        self.collect()
        twin = cluster_doc("seeded-a")
        twin["project"] = "other-project"
        other_key = f"other-project/{LOCATION}/seeded-a"
        first, _ = self.collect(FakeFleet(clusters=[twin]), now=NOW + timedelta(hours=1), full=False, after_upgrade=True, scope_projects="other-project")
        self.assertEqual(([r["cluster"] for r in first["reviews"]], first["outside_fleet"]), ([other_key], [other_key]))
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual((ledger[ur.LEDGER_PROJECTS_KEY], set(ledger["clusters"][other_key])), ([PROJECT], {ur.LEDGER_OPERATIONS_KEY}))
        self.assertEqual([o["route"] for o in ledger["clusters"][other_key][ur.LEDGER_OPERATIONS_KEY]], [ur.ROUTE_AFTER_UPGRADE] * 4)
        second, fleet = self.collect(FakeFleet(clusters=[twin]), now=NOW + timedelta(hours=2), full=False, after_upgrade=True, scope_projects="other-project")
        self.assertTrue(second["quiet"])
        self.assertFalse(any("get-credentials" in " ".join(c) for c in fleet.calls))
        # The sweep wrote the outside cluster no guard, and its ledger entry holds the operations
        # reviewed alone; the next full run that names the project adds it to the fleet set and
        # reviews the cluster in full, its versions recorded and its operations already reviewed.
        self.assertEqual([g for g in first["guards"] if g["cluster"] == other_key], [])
        third, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded"), twin]), now=NOW + timedelta(days=7), scope_projects=f"{PROJECT},other-project")
        self.assertIn(other_key, [r["cluster"] for r in third["reviews"]])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(ledger[ur.LEDGER_PROJECTS_KEY], [PROJECT, "other-project"])
        entry = ledger["clusters"][other_key]
        self.assertEqual((entry["control_plane"], entry["last_run"]), (twin["currentMasterVersion"], ur.fmt_ts(NOW + timedelta(days=7))))
        review = next(r for r in third["reviews"] if r["cluster"] == other_key)
        self.assertTrue(review["reviewed"])
        self.assertEqual({op.get("already_reviewed", {}).get("route") for op in review["what_happened"]["operations"]}, {ur.ROUTE_AFTER_UPGRADE})
        self.assertTrue(any(g["cluster"] == other_key for g in third["guards"]))

    def test_after_upgrade_holds_an_operation_under_fifteen_minutes_old(self):
        self.collect()
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        just_ended = copy.deepcopy(next(o for o in ops_for("seeded-a") if "pinned-inference-pool" in o["targetLink"]))
        just_ended.update(name="operation-fresh", startTime="2026-10-15T17:40:00Z", endTime="2026-10-15T17:50:00Z")
        # Alone, the fresh operation holds its cluster back and the run is quiet.
        quiet, fleet = self.collect(FakeFleet(operations=OPERATIONS + [just_ended]), now=later, full=False, after_upgrade=True)
        self.assertTrue(quiet["quiet"])
        self.assertEqual([(u["cluster"], u["operation"]["name"], u.get("settling")) for u in quiet["upgrading"]], [(SEEDED, "operation-fresh", True)])
        self.assertFalse(any("get-credentials" in " ".join(c) for c in fleet.calls))
        # Beside a settled operation on another cluster, the held cluster is listed with its reason and
        # not reviewed; the next wake, fifteen minutes on, reviews it.
        gemma_op = copy.deepcopy(just_ended)
        gemma_op.update(name="operation-gemma", targetLink=just_ended["targetLink"].replace("/clusters/seeded-a/nodePools/pinned-inference-pool", "/clusters/gemma-gpu-upgraded/nodePools/gpu-pool"), startTime="2026-10-15T17:00:00Z", endTime="2026-10-15T17:20:00Z")
        result, _ = self.collect(FakeFleet(operations=OPERATIONS + [just_ended, gemma_op]), now=later, full=False, after_upgrade=True)
        self.assertEqual([r["cluster"] for r in result["reviews"]], [GEMMA])
        self.assertIn("- " + ur.SETTLING_LINE.format(cluster=SEEDED, operation="UPGRADE_NODES", target="pinned-inference-pool", end="2026-10-15T17:50:00Z", minutes=15), ur.render_report(result))
        self.assertNotIn("operation-fresh", json.dumps(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY]))
        # Fifteen minutes on, a settled and a fresher operation on the one cluster: the floor applies
        # per cluster, so it waits whole and nothing is written (a review of the settled half would
        # grade the fresher pool's displaced pods against a window that does not name their
        # operation); the held line counts the settled operation waiting with it.
        fresher = copy.deepcopy(just_ended)
        fresher.update(name="operation-fresher", startTime="2026-10-15T18:05:00Z", endTime="2026-10-15T18:10:00Z")
        waiting, _ = self.collect(FakeFleet(operations=OPERATIONS + [just_ended, gemma_op, fresher]), now=later + timedelta(minutes=15), full=False, after_upgrade=True)
        self.assertTrue(waiting["quiet"])
        self.assertEqual(waiting["reviews"], [])
        self.assertEqual([(u["cluster"], u["operation"]["name"], u.get("settling"), u.get("waiting")) for u in waiting["upgrading"]], [(SEEDED, "operation-fresher", True, 1)])
        self.assertEqual(ur._upgrading_line(waiting["upgrading"][0], str), ur.SETTLING_LINE.format(cluster=SEEDED, operation="UPGRADE_NODES", target="pinned-inference-pool", end="2026-10-15T18:10:00Z", minutes=15) + ur.SETTLED_WAITING_FORMAT.format(count=1))
        recorded = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY]
        self.assertEqual([o["id"] for o in recorded if o["route"] == ur.ROUTE_AFTER_UPGRADE], [])
        # Once both have settled, one review covers both pools and records both operations.
        last, _ = self.collect(FakeFleet(operations=OPERATIONS + [just_ended, gemma_op, fresher]), now=later + timedelta(minutes=30), full=False, after_upgrade=True)
        self.assertEqual([r["cluster"] for r in last["reviews"]], [SEEDED])
        self.assertEqual([op["name"] for op in last["reviews"][0]["what_happened"]["operations"]], ["operation-fresh", "operation-fresher"])
        self.assertEqual([op.get("already_reviewed") or None for op in last["reviews"][0]["what_happened"]["operations"]], [None, None])
        self.assertIn(ur.AFTER_UPGRADE_REASON_FORMAT.format(count=2, floor=ur.fmt_ts(later + timedelta(minutes=30) - ur.AFTER_UPGRADE_SETTLE)), last["reviews"][0]["what_happened"]["reasons"])
        recorded = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY]
        self.assertEqual([o["id"] for o in recorded if o["route"] == ur.ROUTE_AFTER_UPGRADE], ["operation-fresh", "operation-fresher"])

    def test_usage_errors_are_refused_before_the_lock_and_the_state_files(self):
        # A refused flag set neither waits on another run's lock nor reads a state file: the
        # operator is told the flags are wrong at once, and a corrupt ledger is not set aside by a
        # run that was never going to proceed.
        (self.home / ur.LEDGER_FILENAME).write_text("{not json")
        refused = (
            (["--full", "--scope-projects", PROJECT, "--cluster", SEEDED], ur.FULL_WITH_CLUSTER_TEXT),
            (["--full", "--project", PROJECT], ur.FULL_WITH_PROJECT_TEXT),
            (["--full", "--scope-projects", PROJECT, "--since", "7"], ur.FULL_WITH_SINCE_TEXT),
            (["--after-upgrade", "--full", "--scope-projects", PROJECT], ur.AFTER_UPGRADE_WITH_FULL_TEXT),
            (["--after-upgrade", "--cluster", SEEDED], ur.AFTER_UPGRADE_WITH_CLUSTER_TEXT),
            (["--project", PROJECT, "--report", str(self.home / ur.LATEST_REPORT_LINK)], ur.REPORT_IS_LINK_TEXT.format(name=ur.LATEST_REPORT_LINK)),
            (["--project", PROJECT, "--since", "yesterday"], "--since takes"),
        )
        with mock.patch.object(ur, "acquire_lock", side_effect=AssertionError("the lock must not be taken")), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            for argv, text in refused:
                with self.subTest(argv=argv):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(ur.main(argv), ur.EXIT_USAGE)
                    self.assertIn(text, err.getvalue())
        self.assertEqual((self.home / ur.LEDGER_FILENAME).read_text(), "{not json")
        self.assertEqual([p.name for p in self.home.glob("*unreadable*")], [])

    def test_kubeconfig_directory_and_a_stale_kubeconfig_survive_a_root_hand_run(self):
        # The shared `.kubeconfigs` is made usable by `collect.prepare_kubeconfig` before gcloud runs,
        # in either order of uids: fresh under any umask it is 0755, this uid's and closed to other
        # uids; one this uid made at another mode is brought to it; another uid's (a root hand run's)
        # is moved aside and remade; a stale kubeconfig this uid cannot write is removed; a directory
        # that cannot be made usable is the read's error.
        import collect as fleet_collect  # noqa: PLC0415 -- the shared rule under test

        seeded = {"project": PROJECT, "name": "seeded-a", "location": LOCATION}
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: home}):
            kc = ur.kubeconfig_path(PROJECT, "seeded-a", LOCATION)
            self.assertEqual(kc, Path(home) / ur.KUBECONFIG_SUBDIR / f"kubeconfig_{PROJECT}_seeded-a_{LOCATION}.yaml")
            mask = os.umask(0o077)
            try:
                self.assertEqual(ur.fetch_credentials(seeded, run=FakeFleet()), (kc, None))
            finally:
                os.umask(mask)
            self.assertEqual(stat.S_IMODE(kc.parent.stat().st_mode), fleet_collect.KUBECONFIG_DIR_MODE)
            kc.parent.chmod(0o755)
            kc.write_text("stale")
            kc.chmod(0o400)
            # The stale file is one this uid cannot write, the test's own fact (root would pass the
            # access test): removed before gcloud, whoever runs the suite.
            real_access = os.access
            with mock.patch.object(os, "access", lambda p, mode, *a, **k: False if Path(p) == kc else real_access(p, mode, *a, **k)):
                self.assertEqual(ur.fetch_credentials(seeded, run=FakeFleet()), (kc, None))
            self.assertEqual((stat.S_IMODE(kc.parent.stat().st_mode), kc.exists()), (fleet_collect.KUBECONFIG_DIR_MODE, False))
            # Another uid's directory: moved aside in the parent, which is this uid's, and remade.
            kc.write_text("root's")
            with mock.patch.object(os, "geteuid", return_value=kc.parent.stat().st_uid + 1), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.fetch_credentials(seeded, run=FakeFleet()), (kc, None))
            self.assertFalse(kc.exists())
            self.assertEqual(len([p for p in Path(home).iterdir() if p.name.startswith(ur.KUBECONFIG_SUBDIR + ".unusable-")]), 1)
            self.assertEqual(stat.S_IMODE(kc.parent.stat().st_mode), fleet_collect.KUBECONFIG_DIR_MODE)
            with mock.patch.object(fleet_collect, "prepare_kubeconfig", return_value="refused"):
                self.assertEqual(ur.fetch_credentials(seeded, run=FakeFleet()), (kc, "get-credentials: refused"))
            # A root hand run after the tick: from root's side the directory is another uid's, and root
            # keeps it rather than moving it aside; the tick's stale file is another uid's from root's
            # side too, replaced by a fresh one rather than written through.
            kc.write_text("the tick's")
            # The directory's owner and the stale file's owner are the test's own facts (uid 1), so
            # the keep branch and the replacement are the ones exercised whoever runs the suite, root
            # included, for whom the real file would be its own and writable; the log shows no move-aside.
            with mock.patch.object(os, "geteuid", return_value=fleet_collect.ROOT_UID), owned_by(kc.parent, fleet_collect.ROOT_UID + 1), owned_by(kc, fleet_collect.ROOT_UID + 1), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.fetch_credentials(seeded, run=FakeFleet()), (kc, None))
            self.assertNotIn("moved aside", err.getvalue())
            self.assertEqual((kc.exists(), stat.S_IMODE(kc.parent.stat().st_mode), len([p for p in Path(home).iterdir() if p.name.startswith(ur.KUBECONFIG_SUBDIR + ".unusable-")])), (False, fleet_collect.KUBECONFIG_DIR_MODE, 1))
            # The rename race in the worker pool: the thread whose rename finds the directory already
            # moved (the winner remade it between this thread's stat and rename) reads what stands there
            # and reports no refusal, so its cluster is read this run.
            for earlier in [p for p in Path(home).iterdir() if p.name.startswith(ur.KUBECONFIG_SUBDIR + ".unusable-")]:
                earlier.rename(earlier.with_name("earlier-" + earlier.name))
            real_rename = Path.rename

            def winner_first(path, target):
                real_rename(path, target)
                path.mkdir(0o755)
                raise FileNotFoundError(errno.ENOENT, "No such file or directory")

            with mock.patch.object(os, "geteuid", return_value=kc.parent.stat().st_uid + 1), mock.patch.object(Path, "rename", winner_first), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.fetch_credentials(seeded, run=FakeFleet()), (kc, None))
            self.assertNotIn("could not be moved aside", err.getvalue())
            self.assertEqual((len([p for p in Path(home).iterdir() if p.name.startswith(ur.KUBECONFIG_SUBDIR + ".unusable-")]), stat.S_IMODE(kc.parent.stat().st_mode)), (1, fleet_collect.KUBECONFIG_DIR_MODE))

    def test_the_shared_kubeconfig_directory_is_prepared_once_before_the_pools_open(self):
        # One preparation before any credentials are fetched, so the first wave's threads never race one
        # another's move-aside of a directory another uid left; the per-cluster call then finds the
        # directory this run's. With one worker the order is exact: the pre-pool preparation, then each
        # cluster's own before its `get-credentials`.
        import collect as fleet_collect  # noqa: PLC0415 -- the shared rule under test

        sequence = []
        fleet = FakeFleet()
        real = fleet_collect.usable_kubeconfig_dir

        def prepared(directory):
            sequence.append("prepare")
            return real(directory)

        def run(argv, **kwargs):
            if argv[:4] == ["gcloud", "container", "clusters", "get-credentials"]:
                sequence.append("credentials")
            return fleet(argv, **kwargs)

        with mock.patch.object(fleet_collect, "usable_kubeconfig_dir", prepared), redirect_stderr(io.StringIO()):
            ur.collect(args(), run=run, now=NOW, max_workers=1)
        self.assertEqual((sequence[:3], sequence.count("credentials")), (["prepare", "prepare", "credentials"], 2))

    def test_a_quiet_after_upgrade_wake_names_what_it_holds(self):
        # A wake that writes nothing says why: nothing settled is reviewable yet, and each held cluster's
        # line follows; with nothing held at all it says no settled operation awaits review.
        self.collect()
        just_ended = copy.deepcopy(next(o for o in ops_for("seeded-a") if "pinned-inference-pool" in o["targetLink"]))
        just_ended.update(name="operation-fresh", startTime="2026-10-15T17:40:00Z", endTime="2026-10-15T17:50:00Z")
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        with redirect_stderr(io.StringIO()) as err:
            quiet = ur.collect(args(full=False, after_upgrade=True), run=FakeFleet(operations=OPERATIONS + [just_ended]), now=later)
        self.assertTrue(quiet["quiet"])
        logged = err.getvalue()
        self.assertIn(ur.AFTER_UPGRADE_HELD_LOG, logged)
        self.assertIn(ur.SETTLING_LINE.format(cluster=SEEDED, operation="UPGRADE_NODES", target="pinned-inference-pool", end="2026-10-15T17:50:00Z", minutes=15), logged)
        self.assertNotIn(ur.AFTER_UPGRADE_QUIET_LOG, logged)
        with redirect_stderr(io.StringIO()) as err:
            nothing = ur.collect(args(full=False, after_upgrade=True), run=FakeFleet(), now=later)
        self.assertTrue(nothing["quiet"])
        self.assertIn(ur.AFTER_UPGRADE_QUIET_LOG, err.getvalue())

    def test_an_operation_is_in_the_window_by_its_end_whatever_its_start(self):
        # A long operation (a blue-green soak) starts before the window it ends in, and one still in
        # flight has no end: the listing is bounded by end time, so both reach the rules downstream.
        pinned = next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/nodePools/pinned-inference-pool" in o["targetLink"])
        long_op = {**copy.deepcopy(pinned), "name": "operation-long", "startTime": "2026-09-20T04:00:00Z", "endTime": "2026-10-07T12:00:00Z"}
        ops, error = ur.list_operations(PROJECT, SINCE, run=FakeFleet(operations=OPERATIONS + [long_op]))
        self.assertIsNone(error)
        self.assertIn("operation-long", [o["name"] for o in ops])
        result, _ = self.collect(FakeFleet(operations=OPERATIONS + [long_op]))
        review = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertIn("operation-long", [op["name"] for op in review["what_happened"]["operations"]])
        running = {**copy.deepcopy(pinned), "name": "operation-still-running", "startTime": "2026-09-01T04:00:00Z", "status": "RUNNING"}
        running.pop("endTime", None)
        held, _ = self.collect(FakeFleet(operations=OPERATIONS + [running]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([(u["cluster"], u["operation"]["name"]) for u in held["upgrading"]], [(SEEDED, "operation-still-running")])

    def test_a_recorded_skew_keeps_its_check_whatever_the_weeks_operations(self):
        # A version skew is graded by persistence, never by onset: once recorded it files under
        # `upgrade-symptom-tentative` on a week with an operation in the window as on one without, so
        # the finding's identity does not flip and its guard keeps its check.
        gemma = cluster_doc("gemma-gpu-upgraded")
        gemma["nodePools"][0]["version"] = "1.30.5-gke.1000000"
        gemma["maintenancePolicy"]["window"].pop("maintenanceExclusions")
        master = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_MASTER" and "/clusters/seeded-a" in o["targetLink"]))
        master.update(name="operation-gemma-master", targetLink=master["targetLink"].replace("/clusters/seeded-a", "/clusters/gemma-gpu-upgraded"), startTime="2026-10-14T04:00:00Z", endTime="2026-10-14T04:20:00Z")
        guard = ur.guard_id(GEMMA, 5, "NodePool/default-pool")
        self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]))
        with_op, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma], operations=OPERATIONS + [master]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        [review] = [r for r in with_op["reviews"] if r["cluster"] == GEMMA]
        self.assertEqual(review["what_happened"]["status"], ur.STATUS_UPGRADED)
        [incident] = [i for i in with_op["sections"]["warnings"] if i["cluster"] == GEMMA and i["object"] == "NodePool/default-pool"]
        self.assertEqual((incident["check"], incident["predates_upgrade"]), (ur.CHECK_SYMPTOM_TENTATIVE, False))
        self.assertNotIn(ur.PREDATES_UPGRADE_TEXT, ur.render_report(with_op).split("`NodePool/default-pool`")[1].split("### ")[0])
        self.assertEqual([g["check"] for g in with_op["guards"] if g["id"] == guard], [ur.CHECK_SYMPTOM_TENTATIVE])
        without_op, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma], operations=OPERATIONS + [master]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        [review] = [r for r in without_op["reviews"] if r["cluster"] == GEMMA]
        self.assertEqual(review["what_happened"]["status"], ur.STATUS_REGRADED)
        [incident] = [i for i in without_op["sections"]["warnings"] if i["cluster"] == GEMMA and i["object"] == "NodePool/default-pool"]
        self.assertEqual(incident["check"], ur.CHECK_SYMPTOM_TENTATIVE)
        self.assertEqual([(g["check"], g["reviews"]) for g in without_op["guards"] if g["id"] == guard], [(ur.CHECK_SYMPTOM_TENTATIVE, 2)])

    def test_the_linked_report_is_never_pruned(self):
        # `--full --no-report` writes a JSON stamp and no Markdown, and moves no link: after fourteen such
        # runs the newest stamps are JSON-only and the report the link names would age out of the kept
        # set; the link's stamp is kept whatever its age.
        self.collect()
        reports = self.home / ur.REPORTS_SUBDIR
        link = reports / ur.LATEST_REPORT_LINK
        target = os.readlink(link)
        for day in range(1, ur.REPORTS_KEPT + 2):
            self.collect(no_report=True, now=NOW + timedelta(days=day))
        self.assertEqual(os.readlink(link), target)
        self.assertTrue((reports / target).exists())
        self.assertTrue(link.resolve().exists())
        self.assertEqual(len(list(reports.glob("*Z.json"))), ur.REPORTS_KEPT + 1)

    def test_caller_named_output_parents_keep_the_callers_umask_and_their_files_are_the_stores_mode(self):
        # `make_store_dir` clears the umask for the store's own directories alone: a parent a caller-named
        # `--output`, `--manifest-file` or `--report` creates outside the store is made under the
        # caller's umask, never world-writable, while `reports/` under the store stays 0777. The files
        # inside are `STORE_FILE_MODE` (0644) as every file the collector writes: `mkstemp` would make
        # them 0600 under any umask, and a root hand run's manifest must stay readable by the uid-1000
        # `finish` that reads it.
        with tempfile.TemporaryDirectory() as outside:
            out = Path(outside) / "retro" / "out.json"
            manifest = Path(outside) / "mf" / "m.json"
            report = Path(outside) / "rep" / "r.md"
            mask = os.umask(0o077)
            try:
                self.collect(output=str(out), manifest_file=str(manifest))
                self.collect(report=str(report), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
            finally:
                os.umask(mask)
            for created in (out.parent, manifest.parent, report.parent):
                self.assertEqual(stat.S_IMODE(created.stat().st_mode), ur.STORE_DIR_MODE & ~0o077, created)
            for written in (out, manifest, report):
                self.assertEqual(stat.S_IMODE(written.stat().st_mode), ur.STORE_FILE_MODE, written)
            self.assertEqual(stat.S_IMODE((self.home / ur.REPORTS_SUBDIR).stat().st_mode), ur.STORE_DIR_MODE)

    def test_the_declared_scope_is_swept_exactly_and_nothing_is_listed(self):
        # The fleet is the fleet_scope tool's resolved set: swept as handed, no listing, recorded as
        # the fleet; a project the next scope no longer names is pruned with its clusters and guards.
        result, fleet = self.collect(scope_projects=f"{PROJECT},other-project", manifest_file=str(self.home / "manifest.json"))
        self.assertEqual((result["projects"], result["fleet"]), ([PROJECT, "other-project"], [PROJECT, "other-project"]))
        self.assertFalse(any("projects list" in " ".join(c) or "config get-value" in " ".join(c) for c in fleet.calls))
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        self.assertNotIn("limitations", manifest)
        self.assertNotIn(ur.UNENUMERATED_PROJECTS_TARGET, [c["name"] for c in manifest["clusters"]])
        self.assertFalse(manifest["partial"])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        other = "other-project/us-central1-a/elsewhere"
        ledger["clusters"][other] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        narrowed, _ = self.collect(scope_projects=PROJECT, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((narrowed["fleet"], narrowed["removed_clusters"]), ([PROJECT], [other]))
        self.assertNotIn(other, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])

    def test_a_project_override_is_free_undeclared_and_must_be_inside_a_declared_scope(self):
        # Undeclared: `--project` is a hand run's override and the run is scoped. Declared: an
        # override outside the readable scope is refused before the lock, one inside it runs.
        free, fleet = self.collect(scope_projects=None, project=PROJECT, full=False)
        self.assertEqual((free["projects"], free["scoped"]), ([PROJECT], True))
        self.assertFalse(any("projects list" in " ".join(c) for c in fleet.calls))
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            self.collect(scope_projects=f"{PROJECT},other-project", project="acme-only", full=False)
        self.assertIn("declared scope does not list", str(caught.exception))
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            self.collect(scope_projects=PROJECT, scope_unread="payments-staging=denied", project="payments-staging", full=False)
        self.assertIn("could not read", str(caught.exception))
        inside, _ = self.collect(scope_projects=f"{PROJECT},other-project", project=PROJECT, full=False)
        self.assertEqual(inside["projects"], [PROJECT])
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ur.main(["--scope-projects", PROJECT, "--project", "acme-only"]), ur.EXIT_USAGE)
        self.assertIn("declared scope does not list", err.getvalue())

    def test_exit_lines_name_the_runs_projects(self):
        # The tail every exit after `start` without a manifest carries: the resolved projects,
        # `--cluster`'s included, the listing's note when it was incomplete, `none` when nothing resolved.
        self.assertEqual(ur.exit_projects_text((["b", "a"], [], None), set()), "; this run's projects: a, b")
        self.assertEqual(ur.exit_projects_text((["a"], [], "why"), {"c/us-central1-a/x"}), "; this run's projects: a, c (why)")
        self.assertEqual(ur.exit_projects_text(([], ["no project"], None), set()), "; this run's projects: none")
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            self.collect(after_upgrade=True, since="30d", full=False)
        self.assertEqual(str(caught.exception), ur.AFTER_UPGRADE_WITH_SINCE_TEXT)

    def test_a_held_guard_on_a_cluster_not_read_names_the_reason_not_the_five_reads(self):
        # A review that never reached its reads holds its guards with the review's own error, not
        # the five read names: the credentials failed, or the review raised after the reads
        # answered. A partial read still names the reads that failed.
        self.collect()
        unread, _ = self.collect(FakeFleet(broken=["seeded-a"]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        stale = [w for w in unread["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD and w["cluster"] == SEEDED]
        self.assertTrue(stale)
        report = ur.render_report(unread)
        self.assertEqual(report.count(ur.STALE_UNREAD_TEXT.format(errors="get-credentials rc=1: ERROR: cluster seeded-a not found")), len(stale))
        self.assertNotIn("read partially this run", report)

        def boom(*args, **kwargs):
            raise RuntimeError("planted")

        with mock.patch.object(ur, "collect_symptoms", boom):
            raised, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        stale = [w for w in raised["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD and w["cluster"] == SEEDED]
        self.assertTrue(stale)
        report = ur.render_report(raised)
        self.assertEqual(report.count(ur.STALE_UNREAD_TEXT.format(errors="review failed: RuntimeError('planted')")), len(stale))
        partial, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        report = ur.render_report(partial)
        self.assertIn(ur.STALE_PARTIAL_TEXT.format(failed="pods"), report)
        self.assertNotIn("cluster not read this run", report)

    def test_a_skew_on_a_cluster_with_no_maintenance_policy_is_an_info_line_and_never_row_5(self):
        # Row 5 needs a window; a cluster with no maintenance policy whose pool sits two minors behind
        # gets the Info line naming the readiness watch's pool-skew rule, no entry-5 symptom on the
        # first run or the next, and is not re-selected for the skew.
        bare = cluster_doc("gemma-gpu-upgraded")
        bare.pop("maintenancePolicy")
        bare["currentMasterVersion"] = "1.32.13-gke.2427000"
        bare["nodePools"][0]["version"] = "1.30.5-gke.1000000"
        first, _ = self.collect(FakeFleet(clusters=[bare]))
        [review] = first["reviews"]
        skews_text = "pool default-pool at 1.30.5-gke.1000000, control plane at 1.32.13-gke.2427000 (2 minors apart)"
        self.assertEqual(review["skew_notes"], [ur.SKEW_NO_POLICY_TEXT.format(skews=skews_text)])
        self.assertEqual([s for s in review["what_failed"] if s["category"] == ur.CATEGORY_VERSION_SKEW], [])
        self.assertTrue(any(ur.CATEGORY_VERSION_SKEW in key for key in ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA]["symptoms"]))
        second, _ = self.collect(FakeFleet(clusters=[bare]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(([r["cluster"] for r in second["reviews"]], [u["cluster"] for u in second["unchanged"]]), ([], [GEMMA]))
        self.assertEqual([i for i in second["sections"]["warnings"] if i["object"].startswith("NodePool/")], [])
        self.assertIn(ur.SKEW_NO_POLICY_TEXT.format(skews=skews_text), ur.render_report(first))

    def test_a_forced_cluster_reads_its_own_project_alone(self):
        # `--cluster` without `--project` reads the cluster's own project and nothing else: no
        # `projects list` on an undeclared install, no other declared project's listings, and the
        # exit line names that project alone.
        only, fleet = self.collect(FakeFleet(projects_listed=[PROJECT, "other-project"]), scope_projects=None, project=None, cluster=[SEEDED], full=False)
        self.assertEqual((only["projects"], [r["cluster"] for r in only["reviews"]]), ([PROJECT], [SEEDED]))
        self.assertFalse(any("projects list" in " ".join(c) or "config get-value" in " ".join(c) or "other-project" in " ".join(c) for c in fleet.calls))
        declared, fleet = self.collect(scope_projects=f"{PROJECT},other-project", cluster=[SEEDED], full=False, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(declared["projects"], [PROJECT])
        self.assertFalse(any("other-project" in " ".join(c) for c in fleet.calls))
        listing = FakeFleet(projects_listed=[PROJECT, "other-project"])
        with mock.patch.object(ur, "default_run", listing), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--cluster", SEEDED, "--no-report"]), 0)
        self.assertFalse(any("projects list" in " ".join(c) or "other-project" in " ".join(c) for c in listing.calls))

    def test_a_malformed_cluster_key_is_a_usage_error(self):
        # `--cluster seeded-a` is a bare name, not <project>/<location>/<name>: refused before the
        # lock rather than swept as a project id; an empty part is refused the same way.
        for bad in ("seeded-a", f"{PROJECT}//seeded-a", f"{PROJECT}/{LOCATION}/seeded-a/extra"):
            with self.assertRaises(argparse.ArgumentTypeError) as caught:
                self.collect(scope_projects=None, project=None, cluster=[bad], full=False)
            self.assertEqual(str(caught.exception), ur.CLUSTER_SHAPE_TEXT.format(cluster=bad))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ur.main(["--cluster", "seeded-a"]), ur.EXIT_USAGE)
        self.assertIn(ur.CLUSTER_SHAPE_TEXT.format(cluster="seeded-a"), err.getvalue())
        self.assertFalse((self.home / ur.REPORTS_SUBDIR).exists())

    def test_a_forced_cluster_names_its_project_under_the_overrides_rule(self):
        # `--cluster` names a project as `--project` does: free on an undeclared install, and on a
        # declared one admitted only inside the readable scope; a cluster of a project outside it, or
        # of an unread one, is refused before the lock with the override's reason.
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            self.collect(scope_projects=PROJECT, cluster=["acme-only/us-central1-a/x"], full=False)
        self.assertIn("--cluster acme-only/us-central1-a/x: ", str(caught.exception))
        self.assertIn("declared scope does not list", str(caught.exception))
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            self.collect(scope_projects=PROJECT, scope_unread="payments-staging=denied", cluster=["payments-staging/us-central1-a/x"], full=False)
        self.assertIn("could not read (denied)", str(caught.exception))
        inside, _ = self.collect(scope_projects=PROJECT, cluster=[SEEDED], full=False)
        self.assertEqual(([r["cluster"] for r in inside["reviews"]], inside["scoped"]), ([SEEDED], True))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ur.main(["--scope-projects", PROJECT, "--cluster", "acme-only/us-central1-a/x"]), ur.EXIT_USAGE)
        self.assertIn("--cluster acme-only/us-central1-a/x: ", err.getvalue())
        self.assertFalse((self.home / ur.LOCK_FILENAME).exists())

    def test_a_declared_install_without_the_flags_lists_nothing(self):
        # The sandbox's scope guard: the operator says the install declares a scope, the collector got
        # no collector_args, so it reports that and lists nothing; the probe still answers.
        with mock.patch.dict(os.environ, {fleet_scope_env(): "true"}):
            with self.assertRaises(argparse.ArgumentTypeError) as caught:
                self.collect(scope_projects=None, project=None, full=False)
            self.assertIn("got no collector_args", str(caught.exception))
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.main(["--full"]), ur.EXIT_USAGE)
            self.assertIn("got no collector_args", err.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--probe-lock"]), 0)
            self.assertIn("is free", out.getvalue())
            # A declared scope with nothing readable is a boundary with nothing inside it.
            with self.assertRaises(argparse.ArgumentTypeError) as caught:
                self.collect(scope_projects=None, scope_unread="payments-staging=denied", project=None, full=False)
            self.assertIn("no project this install could read", str(caught.exception))
        self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
        self.assertFalse((self.home / ur.REPORTS_SUBDIR).exists())

    def test_a_cluster_the_scope_excludes_is_dropped_from_the_listing(self):
        # #3081: spec.scope.exclude.clusters bounds every fleet read, so an
        # excluded cluster is never selected for review.
        ur.declared_scope.set("acme", None, "acme/us-central1/lane-b")
        self.addCleanup(ur.declared_scope.set, None, None)
        listing = [{"name": "ka-today", "location": "us-central1"}, {"name": "lane-b", "location": "us-central1"}]
        with mock.patch("sys.stderr"):
            clusters, error = ur.enumerate_clusters("acme", run=lambda argv, **kw: run_of(0, json.dumps(listing)))
        self.assertEqual([c["name"] for c in clusters], ["ka-today"])
        self.assertIsNone(error)

    def test_a_forced_cluster_the_scope_excludes_is_refused_not_reported_unlisted(self):
        # #3081: not "named by --cluster but not listed in its project", which
        # would be untrue: the listing returned it and the run dropped it.
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            ur.validate_args(args(scope_projects=PROJECT, scope_exclude_clusters=f"{PROJECT}/us-central1-a/lane-b",
                                  cluster=[f"{PROJECT}/us-central1-a/lane-b"], full=False))
        self.addCleanup(ur.declared_scope.set, None, None)
        self.assertEqual(str(caught.exception), ur.FORCED_EXCLUDED_TEXT.format(cluster=f"{PROJECT}/us-central1-a/lane-b"))

    def test_main_hands_the_scope_flags_to_the_resolver_and_help_names_them(self):
        with mock.patch.object(ur.declared_scope, "set", side_effect=SystemExit(0)) as handed, self.assertRaises(SystemExit):
            ur.main(["--scope-projects", "ops-mgmt,payments-prod", "--scope-unread", "payments-staging=denied", "--scope-exclude-clusters", "ops-mgmt/us-central1/lane-b"])
        handed.assert_called_once_with("ops-mgmt,payments-prod", "payments-staging=denied", "ops-mgmt/us-central1/lane-b")
        proc = subprocess.run([sys.executable, ur.__file__, "--help"], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--scope-projects", proc.stdout)
        self.assertIn("--scope-unread", proc.stdout)

    def test_after_upgrade_rejects_full_and_cluster(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            self.collect(full=True, after_upgrade=True)
        with self.assertRaises(argparse.ArgumentTypeError):
            self.collect(full=False, after_upgrade=True, cluster=[SEEDED])
        for argv, text in ((["--after-upgrade", "--full", "--scope-projects", PROJECT], ur.AFTER_UPGRADE_WITH_FULL_TEXT), (["--after-upgrade", "--cluster", SEEDED], ur.AFTER_UPGRADE_WITH_CLUSTER_TEXT), (["--after-upgrade", "--since", "30d"], ur.AFTER_UPGRADE_WITH_SINCE_TEXT)):
            with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(ur.main(argv), ur.EXIT_USAGE)
            self.assertIn(text, err.getvalue())

    def test_scoped_run_writes_only_the_operations_it_reviewed(self):
        self.collect()
        before = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        # A --cluster run (no --since) reviews seeded-a again over the widened window: its four
        # operations are already on record from the full run and the report says so; versions,
        # last_run and the symptom set do not move.
        result, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        [review] = result["reviews"]
        self.assertEqual({op["already_reviewed"]["route"] for op in review["what_happened"]["operations"]}, {ur.ROUTE_FULL})
        after = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(after["clusters"][SEEDED], before["clusters"][SEEDED])
        self.assertEqual(after["clusters"][GEMMA], before["clusters"][GEMMA])
        # A scoped run on a cluster the ledger has never seen records only the operations it reviewed;
        # the next full run still reviews the cluster as first seen.
        twin = cluster_doc("seeded-a")
        twin["name"] = "seeded-twin"
        twin_ops = copy.deepcopy(ops_for("seeded-a"))
        for o in twin_ops:
            o["targetLink"] = o["targetLink"].replace("/clusters/seeded-a", "/clusters/seeded-twin")
            o["name"] += "-twin"
        twin_key = f"{PROJECT}/{LOCATION}/seeded-twin"
        fleet = FakeFleet(clusters=[cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded"), twin], operations=OPERATIONS + twin_ops)
        with mock.patch.dict(READS, {"seeded-twin": READS["seeded-a"]}):
            scoped, _ = self.collect(fleet, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), cluster=[twin_key])
            self.assertEqual([(r["cluster"], r["what_happened"]["status"], r["what_happened"]["versions_before"], r["reviewed"]) for r in scoped["reviews"]], [(twin_key, "new", None, True)])
            entry = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][twin_key]
            self.assertEqual(set(entry), {ur.LEDGER_OPERATIONS_KEY})
            self.assertEqual([o["route"] for o in entry[ur.LEDGER_OPERATIONS_KEY]], [ur.ROUTE_SCOPED] * 4)
            full, _ = self.collect(fleet, now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        twin_review = next(r for r in full["reviews"] if r["cluster"] == twin_key)
        self.assertEqual((twin_review["what_happened"]["status"], twin_review["what_happened"]["versions_before"]), ("new", None))
        self.assertEqual({op["already_reviewed"]["route"] for op in twin_review["what_happened"]["operations"]}, {ur.ROUTE_SCOPED})

    def test_reviewed_operations_are_kept_while_inside_the_selection_window(self):
        self.collect()
        self.assertEqual(len(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY]), 4)
        # Three weeks on, the window (the smaller of --since and last_run) has moved past every
        # recorded operation: none can be selected again, so none is kept.
        self.collect(now=datetime(2026, 10, 30, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED][ur.LEDGER_OPERATIONS_KEY], [])

    def test_entry_3_guard_survives_a_recheck_while_the_workload_stays_unavailable(self):
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        inventory = next(w for w in workloads if w["metadata"]["name"] == "inventory-api")
        inventory["spec"]["replicas"] = 2
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["lastTransitionTime"] = "2026-10-07T04:08:00Z"
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        next(p for p in pods if p["metadata"]["name"].startswith("inventory-api-"))["spec"]["nodeName"] = "gke-seeded-a-default-pool-62ac8ee0-d595"
        guard = ur.guard_id(SEEDED, 3, "seeded-stall/Deployment/inventory-api")
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "workloads": workloads, "pods": pods}}):
            first, _ = self.collect()
            self.assertIn(guard, {g["id"] for g in first["guards"]})
            self.assertIn(f"### 3, unclassified — {SEEDED} — `seeded-stall/Deployment/inventory-api`", ur.render_report(first))
            # Unchanged a week on: the operation is outside the window, the Deployment still unavailable;
            # the re-check reads the workloads and keeps the guard.
            second, fleet = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertIn(guard, recheck["refreshed"])
        self.assertIn("workloads", recheck["commands"])
        self.assertIn(guard, {g["id"] for g in second["guards"]})
        # Available again: cleared.
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["status"] = "True"
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "workloads": workloads, "pods": pods}}):
            third, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in third["rechecks"] if r["cluster"] == SEEDED]
        self.assertIn(guard, recheck["cleared"])
        self.assertNotIn(guard, {g["id"] for g in third["guards"]})

    def test_entry_3_guard_survives_a_full_review_while_the_workload_stays_unavailable(self):
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        inventory = next(w for w in workloads if w["metadata"]["name"] == "inventory-api")
        inventory["spec"]["replicas"] = 2
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["lastTransitionTime"] = "2026-10-07T04:08:00Z"
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        next(p for p in pods if p["metadata"]["name"].startswith("inventory-api-"))["spec"]["nodeName"] = "gke-seeded-a-default-pool-62ac8ee0-d595"
        guard = ur.guard_id(SEEDED, 3, "seeded-stall/Deployment/inventory-api")
        fresh = copy.deepcopy(next(o for o in ops_for("seeded-a") if "idle-batch-pool" in o["targetLink"]))
        fresh.update(name="operation-later", startTime="2026-10-15T16:00:00Z", endTime="2026-10-15T16:05:00Z")
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "workloads": workloads, "pods": pods}}):
            first, _ = self.collect()
            self.assertIn(guard, {g["id"] for g in first["guards"]})
            self.assertEqual([g["reads"] for g in first["guards"] if g["id"] == guard], [list(ur.FAILURE_GUARD_READS + ur.RECHECK_SPREAD_READS)])
            # A later upgrade re-reviews the cluster: the old operation is outside the window, so no
            # entry-3 row can be built, but the Deployment is still unavailable and the guard stays.
            second, _ = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
            [review] = [r for r in second["reviews"] if r["cluster"] == SEEDED]
            self.assertTrue(review["reviewed"])
            self.assertEqual([s for s in review["what_failed"] if s["category"] == ur.CATEGORY_UNAVAILABLE], [])
            self.assertIn("seeded-stall/Deployment/inventory-api", review["unavailable_workloads"])
            self.assertIn(guard, {g["id"] for g in second["guards"]})
            # A review whose workloads read failed cannot see the outage either way: the guard is
            # kept, and the stale Warning names the read that failed, not "not reviewed".
            third, _ = self.collect(FakeFleet(operations=OPERATIONS + [fresh], kubectl_fail=[("seeded-a", "workloads")]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
            self.assertIn(guard, {g["id"] for g in third["guards"]})
            [stale] = [w for w in third["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD and w["object"] == "seeded-stall/Deployment/inventory-api"]
            self.assertEqual(stale["partial"], ["workloads"])
            self.assertIn(ur.STALE_PARTIAL_TEXT.format(failed="workloads"), ur.render_report(third))
            self.assertNotIn("cluster not reviewed this run", ur.render_report(third))
        # Available again, the operation still in the window: a full review drops it.
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["status"] = "True"
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "workloads": workloads, "pods": pods}}):
            fourth, _ = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        self.assertNotIn(guard, {g["id"] for g in fourth["guards"]})

    def test_version_skew_under_an_active_exclusion_is_info(self):
        gemma = cluster_doc("gemma-gpu-upgraded")
        gemma["nodePools"][0]["version"] = "1.30.5-gke.1000000"
        result, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]))
        review = next(r for r in result["reviews"] if r["cluster"] == GEMMA)
        skew_text = "pool default-pool at 1.30.5-gke.1000000, control plane at 1.32.13-gke.2427000 (2 minors apart)"
        note = ur.SKEW_OPEN_TEXT.format(skews=skew_text, state="exclusion hold-gpu-minor (NO_MINOR_UPGRADES) is active until 2026-10-21T00:00:00Z")
        self.assertEqual(review["skew_notes"], [note])
        self.assertNotIn(ur.CATEGORY_VERSION_SKEW, {s["category"] for s in review["what_failed"]})
        self.assertNotIn(5, {g["entry"] for g in result["guards"]})
        block = ur.render_report(result).split(ur.SECTION_INFO)[1].split(f"### {GEMMA}")[1].split("### ")[0]
        self.assertIn(note, block)
        # The skew is in the stored set, held or not, so a later run can grade its persistence.
        skew_key = "NodePool/default-pool|version-skew|version skew"
        self.assertIn(skew_key, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA]["symptoms"])
        # The exclusion over: the next run files entry 5 and writes its guard, the daily window kept.
        later, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc), cluster=[GEMMA])
        [review] = later["reviews"]
        self.assertEqual(review["skew_notes"], [])
        [row] = [s for s in review["what_failed"] if s["category"] == ur.CATEGORY_VERSION_SKEW]
        self.assertEqual(entries(row), {(5, ur.MEDIUM)})
        self.assertIn(f"### 5 — {GEMMA} — `NodePool/default-pool` (system)", ur.render_report(later))
        self.assertIn(ur.guard_id(GEMMA, 5, "NodePool/default-pool"), {g["id"] for g in later["guards"]})

    def test_version_skew_under_a_daily_window_is_graded_once_it_persists(self):
        # gemma two minors behind on default-pool, a daily window and no exclusion: the first full run
        # notes the skew with its age and records it; a run inside the open window six days on holds
        # it; the run after seven days re-selects the cluster on the record and files entry 5, under
        # the daily window as under any other; once the pool catches up the guard clears and the key
        # and its date leave the ledger.
        gemma = cluster_doc("gemma-gpu-upgraded")
        gemma["nodePools"][0]["version"] = "1.30.5-gke.1000000"
        gemma["maintenancePolicy"]["window"].pop("maintenanceExclusions")
        skew_key = "NodePool/default-pool|version-skew|version skew"
        skew_text = "pool default-pool at 1.30.5-gke.1000000, control plane at 1.32.13-gke.2427000 (2 minors apart)"
        first, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]))
        review = next(r for r in first["reviews"] if r["cluster"] == GEMMA)
        self.assertEqual(review["skew_notes"], [ur.SKEW_YOUNG_TEXT.format(skews=skew_text, age=ur.SKEW_AGE_FIRST_FORMAT, limit=ur.SKEW_STANDING_DAYS)])
        self.assertNotIn(5, {g["entry"] for g in first["guards"]})
        entry = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA]
        self.assertEqual((skew_key in entry["symptoms"], entry[ur.LEDGER_SKEW_FIRST_SEEN_KEY]), (True, {skew_key: "2026-10-08T18:00:00Z"}))
        # Six days on, inside the open 03:00-07:00 window: re-selected on the record, held as Info.
        held, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]), now=datetime(2026, 10, 15, 4, 0, tzinfo=timezone.utc))
        [review] = [r for r in held["reviews"] if r["cluster"] == GEMMA]
        self.assertEqual((review["what_happened"]["status"], review["what_happened"]["reasons"]), (ur.STATUS_REGRADED, [ur.SKEW_RESELECT_REASON]))
        self.assertEqual(review["skew_notes"], [ur.SKEW_OPEN_TEXT.format(skews=skew_text, state=ur.WINDOW_OPEN_STATE)])
        self.assertEqual([s for s in review["what_failed"] if s["category"] == ur.CATEGORY_VERSION_SKEW], [])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA][ur.LEDGER_SKEW_FIRST_SEEN_KEY], {skew_key: "2026-10-08T18:00:00Z"})
        # Eight days on, the window closed: graded, with the age from the first record.
        second, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        [review] = [r for r in second["reviews"] if r["cluster"] == GEMMA]
        self.assertEqual((review["what_happened"]["status"], review["what_happened"]["reasons"]), (ur.STATUS_REGRADED, [ur.SKEW_RESELECT_REASON]))
        [row] = [s for s in review["what_failed"] if s["category"] == ur.CATEGORY_VERSION_SKEW]
        self.assertEqual((entries(row), row["classifications"][0]["detail"]), ({(5, ur.MEDIUM)}, ur.SKEW_AGE_FORMAT.format(days=8, since="2026-10-08T18:00:00Z")))
        self.assertEqual(review["skew_notes"], [])
        self.assertIn(f"### 5 — {GEMMA} — `NodePool/default-pool` (system)", ur.render_report(second).split(ur.SECTION_WARNINGS)[1].split(ur.SECTION_INFO)[0])
        guard = ur.guard_id(GEMMA, 5, "NodePool/default-pool")
        self.assertIn(guard, {g["id"] for g in second["guards"]})
        self.assertNotIn(ur.PREDATES_UPGRADE_TEXT, ur.render_report(second))
        # A review inside the open window, the cluster re-selected on its record: no row (the roll may
        # still complete), the Info note, and the guard kept and counted as reviewed rather than
        # dropped for want of a fresh guard, so the harness keeps the finding.
        inside, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]), now=datetime(2026, 10, 17, 4, 0, tzinfo=timezone.utc))
        [review] = [r for r in inside["reviews"] if r["cluster"] == GEMMA]
        self.assertEqual((review["what_happened"]["reasons"], review["skew_notes"], [s for s in review["what_failed"] if s["category"] == ur.CATEGORY_VERSION_SKEW]), ([ur.SKEW_RESELECT_REASON], [ur.SKEW_OPEN_TEXT.format(skews=skew_text, state=ur.WINDOW_OPEN_STATE)], []))
        kept = next(g for g in inside["guards"] if g["id"] == guard)
        self.assertEqual((kept["last_seen"], kept["reviews"]), ("2026-10-17T04:00:00Z", 2))
        # A re-check inside the open window keeps the guard too: an older ledger without the stored
        # key leaves the cluster unchanged, and the re-check sees the skew still standing.
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        ledger["clusters"][GEMMA]["symptoms"] = [k for k in ledger["clusters"][GEMMA]["symptoms"] if k != skew_key]
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        rechecked, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]), now=datetime(2026, 10, 18, 4, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in rechecked["rechecks"] if r["cluster"] == GEMMA]
        self.assertEqual(([r["cluster"] for r in rechecked["reviews"]], recheck["cleared"]), ([], []))
        self.assertIn(guard, recheck["refreshed"])
        self.assertIn(skew_key, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA]["symptoms"])
        # The pool caught up: reviewed once more on the record, nothing filed, the guard cleared and
        # the key's date gone with it.
        gemma["nodePools"][0]["version"] = gemma["currentMasterVersion"]
        third, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        [review] = [r for r in third["reviews"] if r["cluster"] == GEMMA]
        self.assertEqual([s for s in review["what_failed"] if s["category"] == ur.CATEGORY_VERSION_SKEW], [])
        self.assertNotIn(guard, {g["id"] for g in third["guards"]})
        entry = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA]
        self.assertEqual((skew_key in entry["symptoms"], entry[ur.LEDGER_SKEW_FIRST_SEEN_KEY]), (False, {}))
        fourth, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a"), gemma]), now=datetime(2026, 10, 29, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([r["cluster"] for r in fourth["reviews"]], [])

    def test_crash_record_blocks_until_reset(self):
        self.collect()
        (self.home / ur.LEDGER_FILENAME).write_text("{broken")
        manifest = str(self.home / "manifest.json")
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
            # The ledger is gone and a crash record sits beside its place: every run refuses.
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
            self.assertIn(f"sits beside no live {ur.LEDGER_FILENAME}", err.getvalue())
            self.assertIn(f"Restore it as {ur.LEDGER_FILENAME}", err.getvalue())
            self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())
            # --dry-run lists what a reset would archive, the record and the live guards file, and
            # moves none; the block stands.
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger", "--dry-run"]), 0)
            [record] = list(self.home.glob(ur.CRASH_RECORD_GLOB))
            self.assertIn(f"would archive 2 file(s) under {self.home / ur.ARCHIVE_SUBDIR}", out.getvalue())
            self.assertIn(record.name, out.getvalue())
            self.assertIn(ur.GUARDS_FILENAME, out.getvalue())
            self.assertFalse((self.home / ur.ARCHIVE_SUBDIR).exists())
            self.assertFalse((self.home / ur.RESET_MARKER_FILENAME).exists())
            # The reset, the second remedy after the restore: the record and the live guards file go
            # to the archive and the marker is left, so the next full run is a baseline the SOP files
            # nothing from.
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger"]), 0)
            self.assertIn("archived 2 file(s)", out.getvalue())
            self.assertEqual((list(self.home.glob(ur.CRASH_RECORD_GLOB)), (self.home / ur.GUARDS_FILENAME).exists()), ([], False))
            self.assertTrue(list((self.home / ur.ARCHIVE_SUBDIR).rglob("ledger.json.unreadable-*")))
            self.assertTrue(list((self.home / ur.ARCHIVE_SUBDIR).rglob(ur.GUARDS_FILENAME)))
            marker = json.loads((self.home / ur.RESET_MARKER_FILENAME).read_text())
            self.assertEqual((marker["version"], marker["reset_at"], sorted(marker["archived"])), (ur.RESET_MARKER_VERSION, "2026-10-08T18:00:00Z", sorted([record.name, ur.GUARDS_FILENAME])))
            # The archive root and its stamp are the store's: made at the store's mode by chmod, not
            # left under the caller's umask, so a root hand reset does not refuse the next uid's.
            [stamped] = [d for d in (self.home / ur.ARCHIVE_SUBDIR).iterdir() if d.is_dir()]
            self.assertEqual((stat.S_IMODE((self.home / ur.ARCHIVE_SUBDIR).stat().st_mode), stat.S_IMODE(stamped.stat().st_mode)), (ur.STORE_DIR_MODE, ur.STORE_DIR_MODE))
            # The baseline: every cluster new, the manifest and the report saying so, the marker gone
            # once the ledger is written; the run after it files as usual.
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report", "--manifest-file", manifest]), 0)
            self.assertTrue((self.home / ur.LEDGER_FILENAME).exists() and (self.home / ur.GUARDS_FILENAME).exists())
            self.assertEqual(json.loads(Path(manifest).read_text())[ur.AFTER_RESET_KEY], True)
            self.assertIn("Baseline after --reset-ledger: the store was archived under", out.getvalue())
            self.assertIn(stamped.name, out.getvalue())
            self.assertFalse((self.home / ur.RESET_MARKER_FILENAME).exists())
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report", "--manifest-file", manifest]), 0)
            self.assertEqual(json.loads(Path(manifest).read_text())[ur.AFTER_RESET_KEY], False)
            self.assertNotIn("Baseline after --reset-ledger", out.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger"]), 0)
            self.assertIn(ur.RESET_LEDGER_NOTHING_TEXT, out.getvalue())

    def test_reset_ledger_takes_the_lock_and_yields_to_a_running_tick(self):
        # The reset moves the state files and writes the marker, so it holds the lock as a run does:
        # while a run holds it, the reset waits the (patched) budget, prints the lock-held line, exits
        # 1 and moves nothing; the dry run only reads and needs no lock; once the lock is free the reset
        # proceeds and holds the lock while it works.
        self.collect()
        (self.home / ur.LEDGER_FILENAME).write_text("{broken")
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
            [record] = list(self.home.glob(ur.CRASH_RECORD_GLOB))
            lock_path = self.home / ur.LOCK_FILENAME
            held = ur.acquire_lock(lock_path)
            try:
                with mock.patch.object(ur, "LOCK_WAIT", timedelta(seconds=0.05)), mock.patch.object(ur, "LOCK_POLL_INTERVAL", timedelta(seconds=0.01)):
                    with redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(ur.main(["--reset-ledger"]), ur.EXIT_LOCK_HELD)
                    self.assertTrue(out.getvalue().startswith(ur.lock_held_line(lock_path, timedelta(seconds=0.05))), out.getvalue())
                    self.assertEqual((record.exists(), (self.home / ur.RESET_MARKER_FILENAME).exists(), (self.home / ur.ARCHIVE_SUBDIR).exists()), (True, False, False))
                    with redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(ur.main(["--reset-ledger", "--dry-run"]), 0)
                    self.assertIn("would archive 2 file(s)", out.getvalue())
            finally:
                held.close()
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger"]), 0)
            self.assertIn("archived 2 file(s)", out.getvalue())
            self.assertEqual((record.exists(), (self.home / ur.RESET_MARKER_FILENAME).exists()), (False, True))
            # The lock was released on the way out.
            again = ur.acquire_lock(lock_path, wait=timedelta(0))
            self.assertIsNotNone(again)
            again.close()

    def test_pruning_runs_after_the_state_writes_and_its_refusal_is_one_line(self):
        # Under --no-report with an outside --output and --manifest-file nothing touches reports/ until
        # the pruning; a link planted there is met after the guards and the ledger are written, so the
        # manifest `finish` reads and the state agree, and the refusal is one logged line, not an exit.
        self.collect()
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        elsewhere = Path(outside.name) / "elsewhere"
        elsewhere.mkdir()
        reports = self.home / ur.REPORTS_SUBDIR
        reports.rename(self.home / "reports-before")
        reports.symlink_to(elsewhere)
        manifest, output = str(Path(outside.name) / "manifest.json"), str(Path(outside.name) / "result.json")
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                rc = ur.main(["--full", "--scope-projects", PROJECT, "--no-report", "--output", output, "--manifest-file", manifest])
        self.assertEqual(rc, 0)
        self.assertEqual((ur.load_json(self.home / ur.LEDGER_FILENAME, {})["updated_at"], ur.load_json(self.home / ur.GUARDS_FILENAME, {})["updated_at"]), ("2026-10-15T18:00:00Z", "2026-10-15T18:00:00Z"))
        self.assertTrue(Path(manifest).exists() and Path(output).exists())
        self.assertIn(ur.PRUNE_FAILED_FORMAT.format(error=ur.STORE_IS_SYMLINK_TEXT.format(path=reports)), err.getvalue())
        self.assertEqual((sorted(p.name for p in elsewhere.iterdir()), reports.is_symlink()), ([], True))

    def test_an_absent_guards_file_beside_a_live_ledger_is_a_crash_record(self):
        # Every run writes the guards and then the ledger, so a live ledger beside no guards file is a
        # hand delete; the guards are the memory the hold rule reads, and a run that started from none
        # would announce every held finding resolved. It is refused like a record, naming the file and
        # the restore; --reset-ledger archives the live ledger and the next full run is the baseline.
        self.collect()
        self.assertTrue((self.home / ur.LEDGER_FILENAME).exists() and (self.home / ur.GUARDS_FILENAME).exists())
        (self.home / ur.GUARDS_FILENAME).unlink()
        with self.assertRaises(ur.StateUnreadable) as caught:
            self.collect()
        self.assertEqual(str(caught.exception), ur.GUARDS_ABSENT_TEXT.format(guards=self.home / ur.GUARDS_FILENAME, ledger=self.home / ur.LEDGER_FILENAME, reports=ur.REPORTS_SUBDIR))
        self.assertTrue((self.home / ur.LEDGER_FILENAME).exists())
        manifest = str(self.home / "manifest.json")
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report"]), ur.EXIT_USAGE)
            self.assertEqual(out.getvalue(), "")
            self.assertTrue(err.getvalue().splitlines()[-1].startswith(f"{self.home / ur.GUARDS_FILENAME} is absent beside a live"), err.getvalue())
            self.assertTrue(err.getvalue().splitlines()[-1].endswith(ur.EXIT_PROJECTS_FORMAT.format(projects=PROJECT, note="")))
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger", "--dry-run"]), 0)
            self.assertIn(f"would archive 1 file(s) under {self.home / ur.ARCHIVE_SUBDIR}", out.getvalue())
            self.assertIn(f": {ur.LEDGER_FILENAME}; nothing moved", out.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger"]), 0)
            self.assertIn("archived 1 file(s)", out.getvalue())
            self.assertEqual(((self.home / ur.LEDGER_FILENAME).exists(), len(list((self.home / ur.ARCHIVE_SUBDIR).rglob(ur.LEDGER_FILENAME)))), (False, 1))
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--no-report", "--manifest-file", manifest]), 0)
            self.assertEqual(json.loads(Path(manifest).read_text())[ur.AFTER_RESET_KEY], True)
            self.assertTrue((self.home / ur.LEDGER_FILENAME).exists() and (self.home / ur.GUARDS_FILENAME).exists())
            self.assertFalse((self.home / ur.RESET_MARKER_FILENAME).exists())

    def test_reports_are_pruned_to_the_newest_fourteen_of_each_kind(self):
        reports = self.home / ur.REPORTS_SUBDIR
        reports.mkdir()
        for i in range(20):
            for suffix in ("", ur.SCOPED_SUFFIX):
                (reports / f"202609{i + 1:02}T000000Z{suffix}.md").write_text("old")
                (reports / f"202609{i + 1:02}T000000Z{suffix}.json").write_text("{}")
        (reports / "notes.md").write_text("kept: not a report name")
        self.collect()
        full = sorted(p.name for p in reports.glob("*Z.md"))
        scoped = sorted(p.name for p in reports.glob("*-scoped.md"))
        self.assertEqual(len(full), ur.REPORTS_KEPT)
        self.assertEqual(full[-1], "20261008T180000Z.md")
        self.assertEqual(full[0], "20260908T000000Z.md")
        self.assertEqual(len(scoped), ur.REPORTS_KEPT)
        self.assertEqual(len(list(reports.glob("*.json"))), 2 * ur.REPORTS_KEPT)
        self.assertTrue((reports / "notes.md").exists())

    def test_report_may_not_be_named_after_the_link(self):
        fleet = FakeFleet()
        with mock.patch.object(ur, "default_run", fleet), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                rc = ur.main(["--full", "--scope-projects", PROJECT, "--report", str(self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK)])
        self.assertEqual(rc, ur.EXIT_USAGE)
        self.assertIn("must not be named", err.getvalue())
        self.assertEqual(fleet.calls, [])  # refused before any read
        self.assertFalse((self.home / ur.REPORTS_SUBDIR).exists())
        self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())

    def test_non_utf8_state_file_is_set_aside_like_any_other(self):
        (self.home / ur.LEDGER_FILENAME).write_bytes(b'{"version": 1, "clusters": {}, "x": "\xff\xfe"}')
        with self.assertRaises(ur.StateUnreadable) as caught:
            self.collect()
        self.assertIn("is unreadable", str(caught.exception))
        self.assertTrue(list(self.home.glob(ur.CRASH_RECORD_GLOB)))

    def test_set_aside_says_when_the_move_failed(self):
        (self.home / ur.LEDGER_FILENAME).write_text("{broken")
        with mock.patch.object(ur.os, "replace", side_effect=PermissionError("read-only directory")):
            with self.assertRaises(ur.StateUnreadable) as caught:
                self.collect()
        self.assertIn("could not be moved aside (read-only directory); it is unchanged in place", str(caught.exception))
        self.assertNotIn("moved to", str(caught.exception))
        self.assertEqual((self.home / ur.LEDGER_FILENAME).read_text(), "{broken")

    def test_checked_list_omits_checks_whose_core_reads_failed(self):
        clean_reads = {**READS["seeded-a"], "events": [], "pdbs": [], "workloads": [], "storage": []}
        with mock.patch.dict(READS, {"seeded-a": clean_reads}):
            result, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods"), ("seeded-a", "nodes")]), cluster=[SEEDED])
        block = ur.render_report(result).split(f"### {SEEDED}")[1]
        self.assertIn(ur.PARTIAL_READ_TEXT.format(failed="pods, nodes"), block)
        risks = next(line for line in block.splitlines() if line.startswith(ur.PART_RISKS))
        checked, _, skipped = risks.partition(ur.NOT_CHECKED_TEXT)
        for entry in ("(12)", "(20)", "(4)", "(18)", "(14;"):
            self.assertNotIn(entry, checked)
            self.assertIn(entry, skipped)
        self.assertIn("(19)", checked)

    def test_only_full_is_full_and_full_rejects_cluster(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            self.collect(full=True, cluster=[SEEDED])
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ur.main(["--full", "--scope-projects", PROJECT, "--cluster", SEEDED]), ur.EXIT_USAGE)
        self.assertIn(ur.FULL_WITH_CLUSTER_TEXT, err.getvalue())
        # A full run records the fleet; the same --project set without --full is scoped and changes nothing.
        self.collect()
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        ledger["clusters"]["other-project/us-central1-a/elsewhere"] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ledger[ur.LEDGER_PROJECTS_KEY] = [PROJECT, "other-project"]
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        scoped, _ = self.collect(full=False, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertTrue(scoped["scoped"])
        self.assertEqual(scoped["scope_reason"], ur.NOT_FULL_TEXT)
        self.assertEqual(scoped["removed_clusters"], [])
        after = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(after[ur.LEDGER_PROJECTS_KEY], [PROJECT, "other-project"])
        self.assertIn("other-project/us-central1-a/elsewhere", after["clusters"])
        self.assertTrue(Path(scoped["report_path"]).name.endswith("-scoped.md"))
        self.assertEqual(os.readlink(self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK), "20261008T180000Z.md")
        # With --full the absent project is pruned and the link moves.
        full, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertFalse(full["scoped"])
        self.assertEqual(full["removed_clusters"], ["other-project/us-central1-a/elsewhere"])
        self.assertEqual(full["fleet"], [PROJECT])
        self.assertEqual(os.readlink(self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK), "20261016T180000Z.md")

    def test_failed_listing_is_the_projects_gap_not_the_runs(self):
        self.collect(scope_projects=f"{PROJECT},other-project")
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        other = "other-project/us-central1-a/elsewhere"
        ledger["clusters"][other] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        guards = ur.load_json(self.home / ur.GUARDS_FILENAME, {})
        guards["guards"].append({**guards["guards"][0], "id": ur.guard_id(other, 7, "apps/Deployment/x"), "cluster": other, "entry": 7, "object": "apps/Deployment/x"})
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, guards)
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        result, _ = self.collect(FakeFleet(list_fail=["other-project"]), now=later, scope_projects=f"{PROJECT},other-project")
        self.assertFalse(result["scoped"])
        self.assertEqual(result["fleet"], [PROJECT, "other-project"])
        self.assertEqual(result["removed_clusters"], [])
        self.assertIn(other, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        self.assertIn(other, {g["cluster"] for g in result["guards"]})
        self.assertEqual([i for i in result["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD and i["cluster"] == other], [])
        report = ur.render_report(result)
        self.assertIn(f"- {other}: its project's listing failed (clusters list rc=1: PERMISSION_DENIED); ledger entry and guards kept unchanged", report.split(ur.INFO_FAILED_READS)[1])
        self.assertEqual(os.readlink(self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK), "20261015T180000Z.md")

    def test_a_zone_timeout_listing_holds_the_silent_zones_clusters(self):
        # gcloud exits 0 when a zone did not respond and lists the clusters it reached, warning on
        # stderr; the siblings read that as an incomplete listing, and so does this collector: the
        # reached cluster is read as usual, the silent zone's cluster keeps its ledger entry and guards,
        # held with the warning as its reason and a `gate-failed` entry, and nothing is pruned or
        # announced resolved; the next complete listing finds it unchanged, not new.
        first, _ = self.collect()
        gemma_guards = {g["id"] for g in first["guards"] if g["cluster"] == GEMMA}
        self.assertTrue(gemma_guards)
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        result, _ = self.collect(FakeFleet(clusters=[cluster_doc("seeded-a")], zone_timeout=[PROJECT]), now=later, manifest_file=str(self.home / "manifest.json"))
        self.assertEqual((result["scoped"], result["removed_clusters"], [u["cluster"] for u in result["unchanged"]]), (False, [], [SEEDED]))
        self.assertIn(GEMMA, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        self.assertTrue(gemma_guards <= {g["id"] for g in result["guards"]})
        failed = ur.render_report(result).split(ur.INFO_FAILED_READS)[1]
        self.assertIn(f"- {PROJECT}: clusters list incomplete: {ZONE_TIMEOUT_STDERR}", failed)
        self.assertIn(f"- {GEMMA}: its project's listing failed (clusters list incomplete: {ZONE_TIMEOUT_STDERR}); ledger entry and guards kept unchanged", failed)
        self.assertNotIn(f"- {SEEDED}: its project's listing failed", failed)
        manifest = json.loads(Path(self.home / "manifest.json").read_text())
        by_name = {e["name"]: e for e in manifest["clusters"]}
        self.assertEqual((by_name[SEEDED]["outcome"], by_name[GEMMA]["outcome"], manifest["partial"]), (ur.MANIFEST_OUTCOME_COLLECTED, ur.MANIFEST_OUTCOME_GATE_FAILED, True))
        self.assertIn("clusters list incomplete", by_name[GEMMA]["error"])
        third, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(([r["cluster"] for r in third["reviews"]], sorted(u["cluster"] for u in third["unchanged"])), ([], [GEMMA, SEEDED]))

    def test_a_cluster_not_running_is_listed_but_not_read(self):
        # A cluster in PROVISIONING, STOPPING or ERROR (anything but the siblings' AUDITABLE_STATUSES)
        # is listed, so it is never pruned, and held with its status as the reason: not selected, not
        # read, its ledger entry and guards untouched, a `gate-failed` manifest entry, a line under
        # Reads that failed and no stale-guard Warning; back in RUNNING it is unchanged, not new.
        first, _ = self.collect()
        gemma_guards = {g["id"] for g in first["guards"] if g["cluster"] == GEMMA}
        provisioning = cluster_doc("gemma-gpu-upgraded")
        provisioning["status"] = "PROVISIONING"
        broken = cluster_doc("seeded-a")
        broken.update(name="stuck", status="ERROR")
        fleet = FakeFleet(clusters=[cluster_doc("seeded-a"), provisioning, broken])
        result, _ = self.collect(fleet, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), manifest_file=str(self.home / "manifest.json"))
        stuck = f"{PROJECT}/{LOCATION}/stuck"
        self.assertEqual((sorted(result["not_running"]), result["removed_clusters"], [r["cluster"] for r in result["reviews"]], [u["cluster"] for u in result["unchanged"]]), (sorted([GEMMA, stuck]), [], [], [SEEDED]))
        self.assertEqual(result["not_running"][GEMMA], ur.NOT_RUNNING_REASON_FORMAT.format(status="PROVISIONING"))
        self.assertFalse(any("get-credentials" in c and ("gemma-gpu-upgraded" in c or "stuck" in c) for c in fleet.calls))
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"]
        self.assertEqual((ledger[GEMMA]["last_run"], stuck in ledger), ("2026-10-08T18:00:00Z", False))
        self.assertTrue(gemma_guards <= {g["id"] for g in result["guards"]})
        self.assertIn(f"- {GEMMA}: " + ur.NOT_RUNNING_REASON_FORMAT.format(status="PROVISIONING"), ur.render_report(result).split(ur.INFO_FAILED_READS)[1])
        manifest = json.loads(Path(self.home / "manifest.json").read_text())
        by_name = {e["name"]: e for e in manifest["clusters"]}
        self.assertEqual((by_name[GEMMA]["outcome"], by_name[GEMMA]["error"], by_name[stuck]["outcome"], manifest["partial"]), (ur.MANIFEST_OUTCOME_GATE_FAILED, ur.NOT_RUNNING_REASON_FORMAT.format(status="PROVISIONING"), ur.MANIFEST_OUTCOME_GATE_FAILED, True))
        self.assertEqual([w for w in result["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD and w["cluster"] == GEMMA], [])
        third, _ = self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(([r["cluster"] for r in third["reviews"]], sorted(u["cluster"] for u in third["unchanged"])), ([], [GEMMA, SEEDED]))

    def test_a_forced_cluster_the_listing_returned_not_running_gets_its_status_line_alone(self):
        # `--cluster` naming a cluster the listing returned in PROVISIONING (STOPPING, ERROR): held with
        # its status as the one line under Reads that failed. "named by --cluster but not listed in its
        # project" is for a cluster the listing did not return, and is not also said of this one.
        self.collect()
        provisioning = cluster_doc("gemma-gpu-upgraded")
        provisioning["status"] = "PROVISIONING"
        fleet = FakeFleet(clusters=[cluster_doc("seeded-a"), provisioning])
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        result, _ = self.collect(fleet, now=later, cluster=[GEMMA])
        self.assertEqual((result["reviews"], [line for line in result["failed_reads"] if GEMMA in line]), ([], [ur.NOT_RUNNING_TEXT.format(cluster=GEMMA, status="PROVISIONING")]))
        self.assertEqual(result["not_running"][GEMMA], ur.NOT_RUNNING_REASON_FORMAT.format(status="PROVISIONING"))
        nope = f"{PROJECT}/{LOCATION}/nope"
        missing, _ = self.collect(fleet, now=later, cluster=[nope])
        self.assertEqual([line for line in missing["failed_reads"] if nope in line], [f"{nope}: named by --cluster but not listed in its project"])

    def test_a_forced_cluster_of_a_project_whose_listing_failed_is_the_listings_failure(self):
        # `--cluster` on a project whose `clusters list` failed: the run cannot say the cluster is not
        # listed, so its line is the listing's failure, as a ledger cluster of an unlisted project gets
        # on a full run, and the manifest carries the cluster gate-failed with it; the ledger entry and
        # the guards stay. "named by --cluster but not listed in its project" is for a listing that answered.
        self.collect()
        before = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        result, _ = self.collect(FakeFleet(list_rc=1), now=later, cluster=[GEMMA], manifest_file=str(self.home / "forced.json"))
        [listing] = [line for line in result["failed_reads"] if line.startswith(f"{PROJECT}: ")]
        self.assertIn("clusters list rc=1", listing)
        self.assertEqual((result["reviews"], [line for line in result["failed_reads"] if GEMMA in line]), ([], [ur.LISTING_FAILED_TEXT.format(cluster=GEMMA, error=listing.split(": ", 1)[1])]))
        self.assertNotIn("not listed in its project", "\n".join(result["failed_reads"]))
        [entry] = [e for e in result["manifest"]["clusters"] if e["name"] == GEMMA]
        self.assertEqual((entry["outcome"], entry["error"], result["manifest"]["partial"], result["manifest"].get("error")), (ur.MANIFEST_OUTCOME_GATE_FAILED, ur.LISTING_FAILED_TEXT.format(cluster=GEMMA, error=listing.split(": ", 1)[1]).split(": ", 1)[1], True, None))
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA], before["clusters"][GEMMA])

    def test_an_after_upgrade_wake_whose_operations_listing_failed_is_recorded_not_quiet(self):
        # The wake's only selection input is the operations listing: when it fails the wake is blind,
        # not quiet. It says so, goes on with nothing to review, and writes what the SOP reads: the
        # listing error under Reads that failed, a gate-failed `project/<id>` entry in the manifest and
        # `partial` true; the ledger does not advance. A wake whose listing answered and found nothing
        # settled stays quiet and writes nothing (test_probe_lock_reports_free_or_held_and_touches_nothing).
        self.collect()
        before = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        manifest_path = self.home / "after.json"
        with redirect_stderr(io.StringIO()) as err:
            result = ur.collect(args(full=False, after_upgrade=True, manifest_file=str(manifest_path)), run=FakeFleet(ops_fail=[PROJECT]), now=later)
        self.assertFalse(result.get("quiet"))
        self.assertIn(ur.AFTER_UPGRADE_BLIND_LOG.format(projects=PROJECT), err.getvalue())
        self.assertEqual((result["reviews"], result["unchanged"], result["operations_unread"]), ([], [], [PROJECT]))
        [line] = [l for l in result["failed_reads"] if l.startswith(f"{PROJECT}: ")]
        manifest = json.loads(manifest_path.read_text())
        [entry] = manifest["clusters"]
        self.assertEqual((entry["name"], entry["outcome"], entry["error"], manifest["partial"], manifest.get("error")), (ur.PROJECT_TARGET_PREFIX + PROJECT, ur.MANIFEST_OUTCOME_GATE_FAILED, line.split(": ", 1)[1], True, None))
        self.assertIn(f"- {line}", ur.render_report(result).split(ur.INFO_FAILED_READS)[1])
        self.assertTrue(Path(result["report_path"]).name.endswith("-scoped.md"))
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"], before["clusters"])

    def test_an_error_incident_does_not_say_it_predates_the_upgrade(self):
        # One object, two rows: a replica crash-looping since before the window (predates) and a
        # replacement the drain displaced, Pending on Insufficient cpu inside it (entry 2, high). The
        # Error wins and the incident's flag is the group's verdict: neither the report nor the candidate
        # says the Error was graded a Warning; the rows' own Since column still says which predates.
        # Still restarting (a termination this hour keeps the row in the window); its onset is its start.
        crashing = pod("api-aaaaa", namespace="seeded-capacity", owner="ReplicaSet", statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "Error", "exitCode": 1, "startedAt": "2026-10-08T16:55:00Z", "finishedAt": "2026-10-08T17:00:00Z"}}, "restartCount": 400}])
        crashing["metadata"]["creationTimestamp"] = crashing["status"]["startTime"] = "2026-09-20T00:00:00Z"
        displaced = pod("api-bbbbb", namespace="seeded-capacity", owner="ReplicaSet", scheduled_message="0/4 nodes are available: 4 Insufficient cpu. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling.")
        displaced["metadata"]["creationTimestamp"] = "2026-10-07T04:10:00Z"
        displaced["status"]["conditions"][0]["lastTransitionTime"] = "2026-10-07T04:10:00Z"
        for p in (crashing, displaced):
            p["metadata"]["ownerReferences"][0]["name"] = "api-7d9f8b6c5"
        obj = "seeded-capacity/ReplicaSet/api-7d9f8b6c5"
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [crashing, displaced]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            result, _ = self.collect(manifest_file=str(self.home / "manifest.json"))
        [incident] = [i for i in result["sections"]["errors"] if i["object"] == obj]
        self.assertEqual((incident["check"], incident["predates_upgrade"], sorted(s["predates_upgrade"] for s in incident["symptoms"])), (ur.CHECK_BROKE_WORKLOAD, False, [False, True]))
        self.assertNotIn(ur.PREDATES_UPGRADE_TEXT, ur.render_report(result).split(f"`{obj}`")[1].split("### ")[0])
        [candidate] = [c for cl in result["manifest"]["clusters"] for c in cl.get("candidates", []) if c["object"].endswith("/api-7d9f8b6c5")]
        self.assertEqual((candidate["severity"], ur.PREDATES_UPGRADE_TEXT in candidate["impact"]), ("major", False))

    def test_newly_displaced_replicas_make_an_already_recorded_row_new(self):
        # A StatefulSet carries no dated failure condition, so its pods are dated by their own evidence.
        def sts_pod(name, scheduled_at, created_at):
            p = pod(name, namespace="seeded-capacity", scheduled_message="0/4 nodes are available: 4 Insufficient cpu.", owner="StatefulSet")
            p["metadata"]["ownerReferences"][0]["name"] = "cache"
            p["metadata"]["creationTimestamp"] = created_at
            p["status"]["conditions"][0]["lastTransitionTime"] = scheduled_at
            return p
        sts = {"kind": "StatefulSet", "metadata": {"name": "cache", "namespace": "seeded-capacity"}, "spec": {"replicas": 2, "template": {"metadata": {"labels": {"app": "cache"}}, "spec": {"containers": [{"name": "c", "image": "busybox:1.36"}]}}}}
        old = sts_pod("cache-0", "2026-09-20T00:00:00Z", "2026-09-20T00:00:00Z")
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [old], "workloads": READS["seeded-a"]["workloads"] + [sts]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            first, _ = self.collect()
        row = next(s for r in first["reviews"] for s in r["what_failed"] if s["object"] == "seeded-capacity/StatefulSet/cache")
        self.assertEqual((row["onset_source"], row["predates_upgrade"]), (ur.ONSET_FROM_POD, True))
        # Next week the cluster upgrades again; one more replica is displaced inside that window.
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        new = sts_pod("cache-1", "2026-10-15T09:30:00Z", "2026-10-15T09:30:00Z")
        drain = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"]))
        drain.update(name="operation-second-drain", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:20:00Z")
        with mock.patch.dict(READS, {"seeded-a": {**reads, "pods": reads["pods"] + [new]}}):
            second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [drain]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        row = next(s for r in second["reviews"] for s in r["what_failed"] if s["object"] == "seeded-capacity/StatefulSet/cache")
        self.assertEqual((row["new_pods"], row["pre_existing_pods"]), (["cache-1"], ["cache-0"]))
        self.assertEqual((row["since"], row["predates_upgrade"]), (ur.SINCE_NEW, False))
        self.assertIn("seeded-capacity/StatefulSet/cache", [i["object"] for i in second["sections"]["errors"]])
        self.assertIn("; 1 pre-existing since 2026-09-20T00:00:00Z (e.g. cache-0)", row["classifications"][0]["evidence"])

    def test_probe_less_crash_loop_is_dated_by_its_start_not_its_last_flip(self):
        # The fixture's own shape: Ready flipped a second after the latest crash, 440 restarts, started before the window.
        looping = pod("legacy-worker", statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": "2026-10-08T17:24:33Z"}}, "restartCount": 440}])
        looping["status"]["startTime"] = "2026-09-01T00:00:00Z"
        looping["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T17:24:34Z"}]
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [looping]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            first, _ = self.collect()
        row = next(s for r in first["reviews"] for s in r["what_failed"] if s["name"] == "legacy-worker")
        self.assertEqual(row["onset"], "2026-09-01T00:00:00Z")
        self.assertTrue(row["predates_upgrade"])
        # A later upgrade with the symptom recorded: still "present before".
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        master = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_MASTER" and "/clusters/seeded-a" in o["targetLink"]))
        master.update(name="operation-later", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:10:00Z")
        looping["status"]["conditions"][0]["lastTransitionTime"] = "2026-10-15T17:59:00Z"
        with mock.patch.dict(READS, {"seeded-a": reads}):
            second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [master]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        row = next(s for r in second["reviews"] for s in r["what_failed"] if s["name"] == "legacy-worker")
        self.assertEqual((row["since"], row["predates_upgrade"]), (ur.SINCE_BEFORE, True))

    def test_owner_onset_dates_a_pod_the_drain_recreated(self):
        # payments-api's pod was created inside the default-pool drain on 10-07 (Saturday's rebuild);
        # its Deployment has been Available=False for a month: the symptom predates the upgrade.
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        payments = next(w for w in workloads if w["metadata"]["name"] == "payments-api")
        payments["status"] = {"conditions": [{"type": "Available", "status": "False", "lastTransitionTime": "2026-09-08T00:00:00Z"}, {"type": "Progressing", "status": "True", "lastTransitionTime": "2026-09-25T17:02:46Z"}]}
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "workloads": workloads}}):
            result, _ = self.collect()
        row = next(s for r in result["reviews"] for s in r["what_failed"] if s["object"] == PAYMENTS)
        self.assertEqual((row["onset_source"], row["onset"], row["recreated_pods"], row["predates_upgrade"]), (ur.ONSET_FROM_POD, "2026-10-07T04:03:40Z", ["payments-api-79b77b8c67-vfrh9"], True))
        self.assertEqual(row["age_proof"], {"what": "Available=False", "since": "2026-09-08T00:00:00Z"})
        self.assertIn("; owner proves age: Available=False since 2026-09-08T00:00:00Z", row["classifications"][0]["evidence"])
        self.assertTrue(next(i for i in result["sections"]["warnings"] if i["object"] == PAYMENTS)["predates_upgrade"])
        # With no False condition the owner proves nothing; its ReplicaSet's age is not proof.
        payments["status"] = {"conditions": [{"type": "Available", "status": "True", "lastTransitionTime": "2026-10-01T00:00:00Z"}]}
        self.assertNotIn(PAYMENTS, ur.owner_age_proofs(workloads))
        self.assertEqual(ur.owner_rollouts(READS["seeded-a"]["owners"])[PAYMENTS], "2026-09-25T17:02:46Z")
        # An Available=False transition inside the window (a probe-less loop's) proves nothing.
        payments["status"] = {"conditions": [{"type": "Available", "status": "False", "lastTransitionTime": "2026-10-08T17:24:34Z"}]}
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "workloads": workloads}}):
            with tempfile.TemporaryDirectory() as fresh_home, mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: fresh_home, ur.STORE_HOME_ENV: fresh_home}), redirect_stderr(io.StringIO()):
                unproven = ur.collect(args(), run=FakeFleet(), now=NOW)
        row = next(s for r in unproven["reviews"] for s in r["what_failed"] if s["object"] == PAYMENTS)
        self.assertEqual(row["age_proof"], {"what": "Available=False", "since": "2026-10-08T17:24:34Z"})
        self.assertEqual((row["predates_upgrade"], row.get("recreated_only")), (False, True))

    def test_available_deployment_with_an_old_replicaset_has_no_owner_evidence(self):
        # Four replicas; one OOM-killed on a node the default-pool drain rebuilt; conditions True; ReplicaSet months
        # old. A pod can run for months on an old ReplicaSet and fail only on the rebuilt node: no proof of age.
        def fleet_reads(created, ready_at):
            dep = {"kind": "Deployment", "metadata": {"name": "api-fleet", "namespace": "seeded-debug"}, "spec": {"replicas": 4, "template": {"metadata": {"labels": {"app": "api-fleet"}}, "spec": {"containers": [{"name": "api", "image": "eclipse-temurin:8u302-jre"}]}}}, "status": {"conditions": [{"type": "Available", "status": "True", "lastTransitionTime": "2026-07-01T00:10:00Z"}, {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable", "lastTransitionTime": "2026-07-01T00:10:00Z"}]}}
            rs = {"kind": "ReplicaSet", "metadata": {"name": "api-fleet-5d8f9c7b6", "namespace": "seeded-debug", "creationTimestamp": "2026-07-01T00:00:00Z", "ownerReferences": [{"kind": "Deployment", "name": "api-fleet"}]}}
            p = pod("api-fleet-5d8f9c7b6-k2m4p", namespace="seeded-debug", images=["eclipse-temurin:8u302-jre"], statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": ready_at}}, "restartCount": 5}], node="gke-seeded-a-default-pool-62ac8ee0-d595")
            p["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "api-fleet-5d8f9c7b6"}]
            p["metadata"]["creationTimestamp"] = created
            p["status"]["startTime"] = created
            p["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": ready_at}]
            return dep, rs, p
        dep, rs, p = fleet_reads("2026-10-07T04:05:00Z", "2026-10-08T17:00:00Z")
        obj = "seeded-debug/Deployment/api-fleet"
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [p], "workloads": READS["seeded-a"]["workloads"] + [dep], "owners": READS["seeded-a"]["owners"] + [rs]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            first, _ = self.collect()
        row = next(s for r in first["reviews"] for s in r["what_failed"] if s["object"] == obj)
        self.assertEqual((row["onset_source"], row["onset"], row["recreated_pods"], row.get("recreated_only"), row["predates_upgrade"], row["age_proof"]), (ur.ONSET_FROM_POD, "2026-10-07T04:05:00Z", ["api-fleet-5d8f9c7b6-k2m4p"], True, False, None))
        self.assertEqual({(c["entry"], c["confidence"]) for c in row["classifications"]}, {(14, ur.MEDIUM)})
        self.assertIn(ur.RECREATED_DETAIL, row["classifications"][0]["detail"])
        self.assertNotIn("owner proves age", row["classifications"][0]["evidence"])
        incident = next(i for i in first["sections"]["warnings"] if i["object"] == obj)
        self.assertTrue(incident["recreated_only"])
        self.assertFalse(incident["predates_upgrade"])
        # A later full run whose stored set lacks it: new, and the high entry-14 signature is an Error; the
        # in-window ReplicaSet is noted as a rollout and decides nothing.
        reads_without = {**READS["seeded-a"], "workloads": READS["seeded-a"]["workloads"] + [dep], "owners": READS["seeded-a"]["owners"] + [rs]}
        with mock.patch.dict(READS, {"seeded-a": reads_without}):
            self.collect(now=datetime(2026, 10, 9, 18, 0, tzinfo=timezone.utc))
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        drain = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/default-pool" in o["targetLink"]))
        drain.update(name="operation-second-drain", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:20:00Z")
        dep, rs, p = fleet_reads("2026-10-15T09:05:00Z", "2026-10-15T17:00:00Z")
        rs["metadata"]["creationTimestamp"] = "2026-10-15T09:02:00Z"
        later_reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [p], "workloads": READS["seeded-a"]["workloads"] + [dep], "owners": READS["seeded-a"]["owners"] + [rs]}
        with mock.patch.dict(READS, {"seeded-a": later_reads}):
            second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [drain]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        row = next(s for r in second["reviews"] for s in r["what_failed"] if s["object"] == obj)
        self.assertEqual((row["since"], row["predates_upgrade"], row.get("recreated_only")), (ur.SINCE_NEW, False, None))
        self.assertEqual({(c["entry"], c["confidence"]) for c in row["classifications"]}, {(14, ur.HIGH)})
        self.assertIn("; rollout during the window: current ReplicaSet created 2026-10-15T09:02:00Z", row["classifications"][0]["evidence"])
        self.assertIn(obj, [i["object"] for i in second["sections"]["errors"]])
        # The same Deployment Available=False for a month: owner evidence, predates the upgrade.
        dep, rs, p = fleet_reads("2026-10-07T04:05:00Z", "2026-10-08T17:00:00Z")
        dep["status"]["conditions"][0] = {"type": "Available", "status": "False", "lastTransitionTime": "2026-09-08T00:00:00Z"}
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [p], "workloads": READS["seeded-a"]["workloads"] + [dep], "owners": READS["seeded-a"]["owners"] + [rs]}}):
            with tempfile.TemporaryDirectory() as fresh_home, mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: fresh_home, ur.STORE_HOME_ENV: fresh_home}):
                with redirect_stderr(io.StringIO()):
                    third = ur.collect(args(), run=FakeFleet(), now=NOW)
        row = next(s for r in third["reviews"] for s in r["what_failed"] if s["object"] == obj)
        self.assertEqual((row["onset_source"], row["onset"], row["predates_upgrade"], row.get("recreated_only")), (ur.ONSET_FROM_POD, "2026-10-07T04:05:00Z", True, None))
        self.assertEqual(row["age_proof"], {"what": "Available=False", "since": "2026-09-08T00:00:00Z"})
        self.assertTrue(next(i for i in third["sections"]["warnings"] if i["object"] == obj)["predates_upgrade"])

    def test_recreated_pod_without_owner_date_is_medium_on_a_first_run(self):
        # A StatefulSet pod created inside the default-pool drain, crash-looping on a cgroup v1 runtime: entry 14
        # names the mechanism and the pool was touched, but a recreation carries a crash loop over.
        p = pod("legacy-db-0", namespace="seeded-shapes", owner="StatefulSet", images=["eclipse-temurin:8u302-jre"], statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-10-08T17:00:00Z"}}, "restartCount": 12}])
        p["metadata"]["ownerReferences"][0]["name"] = "legacy-db"
        p["metadata"]["creationTimestamp"] = "2026-10-07T04:05:00Z"
        p["status"]["startTime"] = "2026-10-07T04:05:00Z"
        p["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-10-08T17:00:01Z"}]
        sts = {"kind": "StatefulSet", "metadata": {"name": "legacy-db", "namespace": "seeded-shapes"}, "spec": {"replicas": 1, "template": {"metadata": {"labels": {"app": "legacy-db"}}, "spec": {"containers": [{"name": "c", "image": "busybox:1.36"}]}}}}
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [p], "workloads": READS["seeded-a"]["workloads"] + [sts]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            first, _ = self.collect()
        obj = "seeded-shapes/StatefulSet/legacy-db"
        row = next(s for r in first["reviews"] for s in r["what_failed"] if s["object"] == obj)
        self.assertEqual((row["onset_source"], row["recreated_pods"], row.get("recreated_only")), (ur.ONSET_FROM_POD, ["legacy-db-0"], True))
        self.assertEqual({(c["entry"], c["confidence"]) for c in row["classifications"]}, {(14, ur.MEDIUM)})
        self.assertIn(ur.RECREATED_DETAIL, row["classifications"][0]["detail"])
        incident = next(i for i in first["sections"]["warnings"] if i["object"] == obj)
        self.assertTrue(incident["recreated_only"])
        self.assertNotIn(obj, [i["object"] for i in first["sections"]["errors"]])
        self.assertIn(ur.RECREATED_TEXT, ur.render_report(first))
        # A later full run grades it by the stored set: recorded, so present before.
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        drain = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/default-pool" in o["targetLink"]))
        drain.update(name="operation-second-drain", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:20:00Z")
        p["metadata"]["creationTimestamp"] = "2026-10-15T09:05:00Z"
        p["status"]["startTime"] = "2026-10-15T09:05:00Z"
        p["status"]["conditions"][0]["lastTransitionTime"] = "2026-10-15T17:00:01Z"
        with mock.patch.dict(READS, {"seeded-a": reads}):
            second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [drain]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        row = next(s for r in second["reviews"] for s in r["what_failed"] if s["object"] == obj)
        self.assertEqual((row["since"], row["predates_upgrade"], row.get("recreated_only")), (ur.SINCE_BEFORE, True, None))
        self.assertEqual({c["confidence"] for c in row["classifications"]}, {ur.HIGH})
        self.assertNotIn(obj, [i["object"] for i in second["sections"]["errors"]])
        # Not recorded by the previous full run: new, and the high signature stands as an Error.
        reads_without = {**READS["seeded-a"], "workloads": READS["seeded-a"]["workloads"] + [sts]}
        with mock.patch.dict(READS, {"seeded-a": reads_without}):
            self.collect(now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        bumped["currentMasterVersion"] = "1.36.5-gke.1000000"
        drain.update(name="operation-third-drain", startTime="2026-10-22T09:00:00Z", endTime="2026-10-22T09:20:00Z")
        p["metadata"]["creationTimestamp"] = "2026-10-22T09:05:00Z"
        p["status"]["startTime"] = "2026-10-22T09:05:00Z"
        p["status"]["conditions"][0]["lastTransitionTime"] = "2026-10-22T17:00:01Z"
        with mock.patch.dict(READS, {"seeded-a": reads}):
            third, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [drain]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        row = next(s for r in third["reviews"] for s in r["what_failed"] if s["object"] == obj)
        self.assertEqual((row["since"], row["predates_upgrade"]), (ur.SINCE_NEW, False))
        self.assertIn(obj, [i["object"] for i in third["sections"]["errors"]])

    def test_crash_loop_since_before_the_window_predates_the_upgrade(self):
        looping = pod("legacy-worker", statuses=[{"name": "c0", "state": {"waiting": {"reason": "CrashLoopBackOff"}}, "lastState": {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": "2026-10-08T17:55:00Z"}}}])
        looping["status"]["startTime"] = "2026-09-01T00:00:00Z"
        looping["status"]["conditions"] = [{"type": "Ready", "status": "False", "lastTransitionTime": "2026-09-08T00:00:00Z"}]
        looping["spec"]["containers"][0]["image"] = "eclipse-temurin:8u302-jre"
        looping["status"]["containerStatuses"][0]["lastState"]["terminated"]["reason"] = "OOMKilled"
        looping["status"]["containerStatuses"][0]["lastState"]["terminated"]["exitCode"] = 137
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [looping]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            result, _ = self.collect()
        review = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        row = next(s for s in review["what_failed"] if s["name"] == "legacy-worker")
        # Restarted since, so the earlier of its start (09-01) and the Ready transition (09-08) dates it.
        self.assertEqual((row["onset"], row["since"]), ("2026-09-01T00:00:00Z", ur.SINCE_FIRST_SEEN))
        self.assertTrue(row["predates_upgrade"])
        self.assertEqual(row["classifications"][0]["confidence"], ur.HIGH)  # the signature is the mechanism; the grade is a Warning all the same
        incident = next(i for i in result["sections"]["warnings"] if i["object"] == "apps/Pod/legacy-worker")
        self.assertTrue(incident["predates_upgrade"])
        self.assertNotIn("apps/Pod/legacy-worker", [i["object"] for i in result["sections"]["errors"]])

    def test_full_refuses_a_project_override_and_since(self):
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            self.collect(full=True, scope_projects=None, project=PROJECT)
        self.assertEqual(str(caught.exception), ur.FULL_WITH_PROJECT_TEXT)
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            self.collect(full=True, since="30")
        self.assertEqual(str(caught.exception), ur.FULL_WITH_SINCE_TEXT)
        self.assertFalse((self.home / ur.LEDGER_FILENAME).exists())

    def test_reset_ledger_archives_beside_a_named_ledger_path(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        ledger = elsewhere / "my-ledger.json"
        ledger.write_text("{broken")
        with self.assertRaises(ur.StateUnreadable):
            self.collect(ledger=str(ledger))
        self.assertTrue(list(elsewhere.glob("my-ledger.json.unreadable-*")))
        with mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger"]), 0)
            self.assertIn(ur.RESET_LEDGER_NOTHING_TEXT, out.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ur.main(["--reset-ledger", "--ledger", str(ledger)]), 0)
        self.assertIn("archived 1 file(s)", out.getvalue())
        self.assertEqual(list(elsewhere.glob("my-ledger.json.unreadable-*")), [])
        result, _ = self.collect(ledger=str(ledger))
        self.assertEqual((result["scoped"], result[ur.AFTER_RESET_KEY], (self.home / ur.RESET_MARKER_FILENAME).exists()), (False, True, False))

    def test_budget_failure_guard_survives_a_master_only_review(self):
        first, _ = self.collect()
        gid = ur.guard_id(SEEDED, 1, "seeded-capacity/PodDisruptionBudget/inference-server")
        self.assertIn(gid, {g["id"] for g in first["guards"]})
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        master = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_MASTER" and "/clusters/seeded-a" in o["targetLink"]))
        master.update(name="operation-master-only", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:10:00Z")
        second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [master]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        kept = next(g for g in second["guards"] if g["id"] == gid)
        self.assertEqual((kept["first_seen"], kept["last_seen"]), ("2026-10-08T18:00:00Z", "2026-10-15T18:00:00Z"))
        # The budget lets a disruption through: the review drops it like any other.
        pdbs = copy.deepcopy(READS["seeded-a"]["pdbs"])
        pdbs[0]["status"]["disruptionsAllowed"] = 1
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pdbs": pdbs}}):
            third, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [master]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        self.assertNotIn(gid, {g["id"] for g in third["guards"]})

    def test_a_still_failing_pod_older_than_the_window_keeps_its_guard_across_a_review(self):
        # A master-only upgrade a week on selects the cluster with a window that starts at the
        # operation. payments-api's OOM-killed pod last did anything before it (the fixture's stamps are
        # a week old), so the review's symptom pass does not grade it again, but the API still shows the
        # Deployment failing: the guard is held as a re-check would hold it, counted as reviewed, and the
        # manifest carries its held candidate with the persistence, instead of the guard being cleared
        # and the finding announced resolved.
        first, _ = self.collect()
        obj = "seeded-debug/Deployment/payments-api"
        gid = ur.guard_id(SEEDED, 14, obj)
        self.assertIn(gid, {g["id"] for g in first["guards"]})
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        master = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_MASTER" and "/clusters/seeded-a" in o["targetLink"]))
        master.update(name="operation-master-only", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:10:00Z")
        second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [master]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), manifest_file=str(self.home / "manifest.json"))
        [review] = [r for r in second["reviews"] if r["cluster"] == SEEDED]
        self.assertEqual(review["what_happened"]["status"], ur.STATUS_UPGRADED)
        self.assertNotIn(obj, {s["object"] for s in review["what_failed"]})
        self.assertIn(obj, review["failing_objects"])
        kept = next(g for g in second["guards"] if g["id"] == gid)
        self.assertEqual((kept["first_seen"], kept["last_seen"], kept["reviews"]), ("2026-10-08T18:00:00Z", "2026-10-15T18:00:00Z", 2))
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        [held] = [c for e in manifest["clusters"] if e["name"] == SEEDED for c in e.get("candidates") or [] if (c["namespace"], c["object"]) == ("seeded-debug", "Deployment/payments-api")]
        self.assertEqual((held["severity"], held["persistence"], held["check"]), (ur.MANIFEST_SEVERITY_MINOR, ["persists since 2026-10-08T18:00:00Z, 2 review(s)"], kept["check"]))
        # The same review with the pod healthy again and a replica merely starting beside it (Pending,
        # scheduled, twenty seconds old): nothing holds the guard, since the still-failing set is graded
        # as the re-check grades it, with the starting grace, and it is cleared.
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        for pod_doc in pods:
            if pod_doc["metadata"]["name"].startswith("payments-api-"):
                pod_doc["status"]["phase"] = ur.PHASE_RUNNING
                pod_doc["status"]["containerStatuses"] = [{"name": "api", "ready": True, "restartCount": 0, "state": {"running": {"startedAt": "2026-10-15T10:00:00Z"}}}]
                pod_doc["status"]["conditions"] = [{"type": "Ready", "status": "True", "lastTransitionTime": "2026-10-15T10:00:00Z"}]
        newborn = copy.deepcopy(next(p for p in pods if p["metadata"]["name"].startswith("payments-api-")))
        newborn["metadata"]["name"] = "payments-api-5f6d7c8b9-new00"
        newborn["status"] = {"phase": ur.PHASE_PENDING, "startTime": "2026-10-16T17:59:40Z", "containerStatuses": [], "conditions": [{"type": "PodScheduled", "status": "True", "lastTransitionTime": "2026-10-16T17:59:40Z"}]}
        pods.append(newborn)
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": pods, "events": []}}):
            third, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [master]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), cluster=[SEEDED])
        self.assertNotIn(gid, {g["id"] for g in third["guards"]})

    def test_unchanged_cluster_versions_are_refreshed(self):
        self.collect()
        grown = cluster_doc("seeded-a")
        grown["nodePools"].append({"name": "new-pool", "version": "1.35.8-gke.1380001", "status": "RUNNING", "config": {"effectiveCgroupMode": ur.CGROUP_V2_MODE}})
        result, _ = self.collect(FakeFleet(clusters=[grown, cluster_doc("gemma-gpu-upgraded")]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(result["reviews"], [])
        entry = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]
        self.assertIn("new-pool", entry["node_pools"])
        self.assertEqual(entry["last_run"], "2026-10-08T18:00:00Z")

    def test_budget_that_holds_two_consecutive_drains_is_an_error_each_time(self):
        first, _ = self.collect()
        self.assertIn("seeded-capacity/PodDisruptionBudget/inference-server", [i["object"] for i in first["sections"]["errors"]])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertTrue(any(k.startswith("seeded-capacity/PodDisruptionBudget/inference-server|pdb|disruptionsAllowed=0|op=operation-1791433235916") for k in ledger["clusters"][SEEDED]["symptoms"]))
        # A week later the pool is drained again and the budget holds it again: a new incident of a new operation.
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        drain = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"]))
        drain.update(name="operation-second-hold", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T10:30:00Z")
        second, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [drain]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        row = next(s for r in second["reviews"] for s in r["what_failed"] if s["category"] == "pdb")
        self.assertEqual((row["since"], row["predates_upgrade"], row["operation"]), (ur.SINCE_NEW, False, "operation-second-hold"))
        self.assertIn("seeded-capacity/PodDisruptionBudget/inference-server", [i["object"] for i in second["sections"]["errors"]])

    def test_failed_review_keeps_the_pre_upgrade_versions_for_the_retry(self):
        self.collect()
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        failed, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], broken=["seeded-a"]), now=later)
        review = next(r for r in failed["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual((review["reviewed"], review["partial"]), (False, list(ur.CORE_READS)))
        entry = ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]
        self.assertEqual((entry["control_plane"], entry["last_run"], entry["partial_read"]), ("1.35.8-gke.1380001", "2026-10-08T18:00:00Z", "2026-10-15T18:00:00Z"))
        # The retry, even with the operations listing down, is selected by the version diff and reports before and after.
        retry, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], ops_fail=[PROJECT]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        review = next(r for r in retry["reviews"] if r["cluster"] == SEEDED)
        self.assertTrue(review["reviewed"])
        self.assertEqual((review["what_happened"]["versions_before"]["control_plane"], review["what_happened"]["versions_after"]["control_plane"]), ("1.35.8-gke.1380001", "1.36.4-gke.1247000"))
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]["control_plane"], "1.36.4-gke.1247000")

    def test_unread_operations_leave_the_pool_gate_unknown(self):
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        self.collect()
        result, _ = self.collect(FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], ops_fail=[PROJECT]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        review = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        details = [c["detail"] for s in review["what_failed"] for c in s["classifications"] if c["entry"] is not None]
        self.assertTrue(details)
        # Entry 2 names its mechanism and would be high: it says the gate is unknown, never closed.
        capacity = [c["detail"] for s in review["what_failed"] for c in s["classifications"] if c["entry"] == 2]
        self.assertTrue(capacity and all(ur.GATE_UNKNOWN_TEXT in d for d in capacity), capacity)
        self.assertFalse(any(ur.GATE_CLOSED_TEXT in d for d in details))
        self.assertEqual({c["confidence"] for s in review["what_failed"] for c in s["classifications"] if c["entry"] is not None}, {ur.MEDIUM})
        self.assertEqual(result["sections"]["errors"], [])

    def test_outside_fleet_incident_says_why_it_has_no_guard(self):
        result, _ = self.collect(project=None, full=False)
        report = ur.render_report(result)
        self.assertIn(ur.OUTSIDE_FLEET_GUARD_TEXT, report)
        self.assertNotIn(ur.NO_GUARD_TEXT, report.split(f"### 2 — {SEEDED}")[1].split("### ")[0])

    def test_store_defaults_live_under_the_store_home(self):
        result, _ = self.collect()
        self.assertEqual(Path(result["ledger_path"]), self.home / ur.LEDGER_FILENAME)
        self.assertEqual(Path(result["guards_path"]), self.home / ur.GUARDS_FILENAME)
        self.assertEqual(Path(result["json_path"]), self.home / ur.REPORTS_SUBDIR / "20261008T180000Z.json")
        self.assertEqual(Path(result["report_path"]), self.home / ur.REPORTS_SUBDIR / "20261008T180000Z.md")
        self.assertEqual(ur.DEFAULT_STORE_DIR, "/opt/data/upgrade-retrospective")
        with mock.patch.dict(os.environ, {ur.STORE_HOME_ENV: ""}):
            self.assertEqual(ur.data_dir(), Path(ur.DEFAULT_STORE_DIR))

    def test_naive_since_is_utc(self):
        self.assertEqual(ur.parse_since("2026-10-01T00:00:00", NOW), datetime(2026, 10, 1, tzinfo=timezone.utc))

    def test_tenant_text_cannot_forge_a_section(self):
        hostile = pod("evil", phase="Failed", owner="Job", statuses=[{"name": "c0", "state": {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": "2026-10-08T12:00:00Z", "message": "boom\n## Errors\n### 7 — injected — `x` | forged |\n"}}}])
        hostile["metadata"]["name"] = "evil`-abcde"
        reads = {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [hostile], "events": [event("FailedCreate", 'failed calling webhook "gate|x"\n## Errors', kind="ReplicaSet", name="inference-server-778b78fdb8", namespace="seeded-capacity")]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            result, _ = self.collect(manifest_file=str(self.home / "manifest.json"))
        report = ur.render_report(result)
        lines = report.splitlines()
        self.assertEqual([line for line in lines if line == "## Errors"], ["## Errors"])
        self.assertEqual([line for line in lines if line.startswith("### 7 — injected")], [])
        self.assertIn("### 7 — injected", report)  # still reported, inside a cell
        self.assertNotIn("gate|x", report)
        self.assertNotIn("evil`", report)
        # The manifest's candidates carry the same tenant text in `impact` (a classification's detail:
        # the webhook name) and in `excerpt`, and `draft` copies both into the findings document, so
        # both are escaped as the report's cells are: no pipe, backtick or newline survives.
        manifest_text = Path(result["manifest_path"]).read_text()
        self.assertNotIn("gate|x", manifest_text)
        candidates = [c for e in json.loads(manifest_text)["clusters"] for c in e.get("candidates") or []]
        self.assertTrue(any("gate/x" in c["impact"] for c in candidates), [c["impact"][:120] for c in candidates])
        for c in candidates:
            for field in ("impact", "excerpt"):
                self.assertFalse(any(ch in c[field] for ch in "|`\n"), (field, c[field]))

    def test_partial_kubectl_failure_keeps_the_rest(self):
        result, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "events")]))
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertFalse(seeded["reviewed"])
        self.assertEqual(seeded["partial"], ["events"])
        self.assertTrue(seeded["what_failed"])
        self.assertEqual([e.split(":")[0] for e in seeded["read_errors"]], ["events"])
        self.assertEqual([s for s in seeded["what_failed"] if s["category"] == "event"], [])
        self.assertIn(f"- {SEEDED}: events: kubectl get --raw '/api/v1/events?limit=500&fieldSelector=type%3DWarning' rc=1", ur.render_report(result).split(ur.INFO_FAILED_READS)[1])

    def test_failed_cluster_listing_is_a_failed_read(self):
        result, _ = self.collect(FakeFleet(list_rc=1))
        self.assertEqual(result["reviews"], [])
        self.assertEqual(len(result["failed_reads"]), 1)
        self.assertIn("clusters list rc=1", result["failed_reads"][0])

    def test_cluster_flag_restricts_and_forces(self):
        self.collect()  # a ledger with both clusters reviewed
        result, fleet = self.collect(cluster=[GEMMA], now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([(r["cluster"], r["what_happened"]["status"]) for r in result["reviews"]], [(GEMMA, "forced")])
        self.assertEqual(result["unchanged"], [])
        self.assertFalse(any("get-credentials" in " ".join(c) and "seeded-a" in c for c in fleet.calls))
        # A --cluster run is scoped: seeded-a's live guards are outside it and not reported as stale.
        self.assertTrue(result["scoped"])
        self.assertEqual([i for i in result["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD], [])
        self.assertEqual(result["scope_reason"], f"{ur.NOT_FULL_TEXT}; --cluster named {GEMMA}")
        self.assertIn(ur.INFO_SCOPED.format(reason=result["scope_reason"]), ur.render_report(result))
        self.assertTrue(Path(result["report_path"]).name.endswith("-scoped.md"))
        self.assertEqual(os.readlink(self.home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK), "20261008T180000Z.md")
        missing, _ = self.collect(cluster=[f"{PROJECT}/{LOCATION}/nope"])
        self.assertEqual(missing["reviews"], [])
        self.assertIn("named by --cluster but not listed", missing["failed_reads"][0])

    def test_discovery_runs_without_project_flag(self):
        # An install that declares no scope and a hand run without flags: the listing, as before.
        result, fleet = self.collect(project=None, scope_projects=None)
        self.assertEqual(result["projects"], [PROJECT])
        self.assertTrue(any("projects list" in " ".join(c) for c in fleet.calls))
        # No environment variable takes part, as collect.py's discover_fleet.
        with mock.patch.dict(os.environ, {"MONITORED_PROJECT_IDS": "a-project,b-project", "GKE_PROJECT_ID": "c-project"}):
            result, fleet = self.collect(project=None, scope_projects=None)
        self.assertEqual(result["projects"], [PROJECT])
        self.assertEqual([c for c in fleet.calls if "config" in c], [["gcloud", "config", "get-value", "project"]])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_markdown_sections(self):
        with redirect_stderr(io.StringIO()):
            result = ur.collect(args(), run=FakeFleet(), now=NOW)
        report = ur.render_report(result)
        self.assertTrue(report.startswith("# Upgrade retrospective 2026-10-08\n"))
        errors, rest = report.split(ur.SECTION_ERRORS)[1].split(ur.SECTION_WARNINGS)
        warnings, info = rest.split(ur.SECTION_INFO)
        # Errors: entry numbers first, then cluster, then object; the four parts inline.
        # Two of inference-server's three Pending pods were displaced inside the pinned-inference-pool
        # drain; a Pending replica created in the window is new. The third has waited since 09-25.
        self.assertEqual([line for line in errors.splitlines() if line.startswith("### ")], [
            f"### 2 — {SEEDED} — `{INFERENCE}`",
            f"### 1 — {SEEDED} — `seeded-capacity/PodDisruptionBudget/inference-server`",
        ])
        inference = errors.split("### 2 —")[1].split("### 1 —")[0]
        self.assertNotIn(ur.PREDATES_UPGRADE_TEXT, inference)
        self.assertIn("; e.g. inference-server-778b78fdb8-ld26r; 1 pre-existing since 2026-09-25T17:02:48Z (e.g. inference-server-778b78fdb8-cp2pf)", inference)
        for part in (ur.PART_WHAT_HAPPENED, ur.PART_WHAT_FAILED, ur.PART_MITIGATE, ur.PART_MITIGATION_SET_UP):
            self.assertIn(part, inference)
        self.assertIn("| UPGRADE_NODES | pinned-inference-pool | 2026-10-08T04:20:35Z | 2026-10-08T05:24:10Z | 63 min | DONE |  |", inference)
        self.assertIn("| control plane | - | 1.35.8-gke.1380001 |", inference)
        self.assertIn("| Unschedulable | first seen | 2. No spare capacity for the displaced pods | high | 3 of 4 pods: Insufficient cpu; e.g. inference-server-778b78fdb8-ld26r; 1 pre-existing since 2026-09-25T17:02:48Z (e.g. inference-server-778b78fdb8-cp2pf) |", inference)
        # One entry per symptom: the "didn't match" clauses for the pools the pod does not target are
        # not a second finding, so entry 12 appears nowhere on this incident.
        self.assertNotIn("12. A node label is removed", inference)
        self.assertIn(f"- guard `{ur.guard_id(SEEDED, 2, INFERENCE)}` failure entry 2 (high), first seen 2026-10-08T18:00:00Z", inference)
        self.assertIn("Read today: the readiness mode of `fleet-upgrade-verification` grades it `blocked`, and the obtainability audit reports it as `blocking-pdb`.", errors)
        # Warnings: medium, system, unclassified.
        headings = [line for line in warnings.splitlines() if line.startswith("### ")]
        self.assertEqual(headings, [
            f"### 2 — {GEMMA} — `{KUBE_DNS}` (system)",
            f"### 6 — {GEMMA} — `{TUNER}`",
            f"### 14 — {SEEDED} — `{PAYMENTS}`",
            f"### unclassified — {SEEDED} — `seeded-stall/Deployment/inventory-api`",
        ])
        self.assertIn(f"{ur.PART_WHAT_HAPPENED} new (first seen); channel EXTENDED; cluster status RUNNING.", warnings)
        self.assertIn(ur.NO_OPERATION_LINE, warnings.split("### 2")[1].split("### 6")[0])
        self.assertIn("| Error | first seen | 6. A served API version is removed (best effort: a name, not an API call) | medium | 2 of 2 pods: CronJob pod in Error; name mentions flowcontrol", warnings)
        self.assertIn(f"- guard `{ur.guard_id(SEEDED, 14, PAYMENTS)}` failure entry 14 (medium), first seen 2026-10-08T18:00:00Z", warnings)
        # Info: one block per reviewed cluster, with the next upgrade, the risks and the baseline.
        self.assertIn(f"### {SEEDED} — 4 incident(s) above", info)
        self.assertIn(f"### {GEMMA} — 2 incident(s) above", info)
        seeded_block = info.split(f"### {SEEDED}")[1]
        self.assertIn(f"{ur.PART_NEXT_UPGRADE} channel REGULAR; target 1.35.8-gke.1225000; cluster at 1.35.8-gke.1380001, at or ahead of the target. Window: daily at 03:00 UTC for 4h; next opens 2026-10-09T03:00:00Z. Exclusions: none.", seeded_block)
        self.assertIn("| `seeded-shapes/Deployment/legacy-registry-pull` | 20. Images on a retired registry | high | image k8s.gcr.io/pause:3.9 |", seeded_block)
        self.assertIn(f"{ur.PART_BASELINE} control plane 1.35.8-gke.1380001; pools default-pool 1.35.8-gke.1380001, idle-batch-pool 1.35.8-gke.1380001, pinned-inference-pool 1.35.8-gke.1380001; 23 pods, 1 budgets, 9 shapes. Symptom baseline recorded: 4 symptom(s), 4 first seen. first run: graded by onset only, no previous symptom set. Guards written: 13.", seeded_block)
        gemma_block = info.split(f"### {GEMMA}")[1].split("### ")[0]
        self.assertIn("behind the target. Window: DAILY at", gemma_block)
        self.assertIn("Exclusions: hold-gpu-minor (NO_MINOR_UPGRADES) until 2026-10-21T00:00:00Z [active].", gemma_block)
        self.assertNotIn(ur.NONE_LINE, info)
        # `_none_` is reserved for an empty severity section: an unclassified
        # incident says what it lacks instead.
        self.assertNotIn(ur.NONE_LINE, report)
        self.assertIn(ur.UNCLASSIFIED_MITIGATION_TEXT, warnings)
        self.assertIn(f"- guard `{SEEDED}#failure#unclassified#seeded-stall/Deployment/inventory-api` failure entry unclassified (medium), first seen 2026-10-08T18:00:00Z", warnings)
        self.assertNotIn(ur.NO_GUARD_TEXT, warnings)

    def test_info_lists_clean_unchanged_and_failed(self):
        reads_clean = {**READS["seeded-a"], "pods": [p for p in READS["seeded-a"]["pods"] if p["status"]["phase"] == "Running" and "payments" not in p["metadata"]["name"]], "events": [], "pdbs": []}
        with mock.patch.dict(READS, {"seeded-a": reads_clean}):
            with redirect_stderr(io.StringIO()):
                first = ur.collect(args(), run=FakeFleet(broken=["gemma-gpu-upgraded"]), now=NOW)
        report = ur.render_report(first)
        info = report.split(ur.SECTION_INFO)[1]
        self.assertIn(f"### {SEEDED} — clean", info)
        self.assertNotIn(f"### {GEMMA}", info)
        clean_block = info.split(f"### {SEEDED} — clean")[1]
        for part in (ur.PART_WHAT_HAPPENED, ur.PART_NEXT_UPGRADE, ur.PART_RISKS, ur.PART_BASELINE):
            self.assertIn(part, clean_block)
        self.assertNotIn(ur.PART_MITIGATE, clean_block)
        self.assertNotIn(ur.NONE_LINE, clean_block.split(ur.INFO_FAILED_READS)[0])
        self.assertIn(f"{ur.INFO_FAILED_READS}\n\n- {GEMMA}: get-credentials rc=1", info)
        self.assertEqual(first["sections"]["errors"], [])
        self.assertIn(f"{ur.SECTION_ERRORS}\n\n{ur.NONE_LINE}\n", report)
        with redirect_stderr(io.StringIO()):
            second = ur.collect(args(), run=FakeFleet(broken=["gemma-gpu-upgraded"]), now=NOW)
        info = ur.render_report(second).split(ur.SECTION_INFO)[1]
        self.assertIn(f"{ur.INFO_UNCHANGED}\n\n- {SEEDED} at 1.35.8-gke.1380001; last upgrade operation 2026-10-08T04:20:35Z; next target 1.35.8-gke.1225000; last reviewed 2026-10-08T18:00:00Z", info)

    def test_failed_operation_is_an_error_incident(self):
        ops = copy.deepcopy(OPERATIONS)
        errored = next(o for o in ops if o.get("error"))
        bad = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/idle-batch-pool" in o["targetLink"])
        bad["error"], bad["statusMessage"] = errored["error"], errored["statusMessage"]
        with redirect_stderr(io.StringIO()):
            result = ur.collect(args(), run=FakeFleet(operations=ops), now=NOW)
        op_incident = next(i for i in result["sections"]["errors"] if i["kind"] == ur.INCIDENT_OPERATION)
        # The incident is its own kind, keyed by the operation's name; type and target are in the text.
        self.assertEqual(op_incident["object"], f"Operation/{bad['name']}")
        report = ur.render_report(result)
        self.assertIn(f"### operation DONE — {SEEDED} — `Operation/{bad['name']}`", report)
        self.assertIn(ur.OPERATION_GUARD_FORMAT.format(id=ur.guard_id(SEEDED, ur.ENTRY_OPERATION, f"Operation/{bad['name']}"), first_seen="2026-10-08T18:00:00Z", reviews=1, type="UPGRADE_NODES", target="idle-batch-pool"), report)
        self.assertIn(f"{ur.PART_WHAT_FAILED} UPGRADE_NODES on idle-batch-pool ended DONE: Instance", report)
        self.assertIn(f"{ur.PART_MITIGATE} {ur.OPERATION_MITIGATE_TEXT}", report)
        # The manifest candidate's impact is the report's sentence; entry 2's repair joins it only
        # when GKE's error is capacity-shaped (the fixture's stockout is), never for a webhook refusal.
        candidate = ur._incident_candidate(op_incident, None)
        self.assertTrue(candidate["impact"].startswith(ur.OPERATION_MITIGATE_TEXT))
        self.assertIn(ur.MITIGATIONS[2]["mitigate_after"], candidate["impact"])
        refused = copy.deepcopy(op_incident)
        refused["operation"] = {**op_incident["operation"], "error": 'admission webhook "gate.example.io" denied the request'}
        self.assertEqual(ur._incident_candidate(refused, None)["impact"], ur.OPERATION_MITIGATE_TEXT)

    def test_main_writes_report_and_latest_link(self):
        home = Path(self.tmp.name)
        report_path = home / "reports" / "20261008T180000Z.md"
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = ur.main(["--full", "--scope-projects", PROJECT, "--output", str(home / "out.json"), "--report", str(report_path)])
        self.assertEqual(rc, 0)
        self.assertTrue(out.getvalue().startswith("# Upgrade retrospective 2026-10-08"))
        self.assertEqual(report_path.read_text(), out.getvalue())
        link = report_path.parent / ur.LATEST_REPORT_LINK
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), report_path.name)
        self.assertEqual(link.name, "upgrade-retro-report.md")
        self.assertFalse(list(report_path.parent.glob("*.tmp*")))
        self.assertTrue((home / "out.json").exists())
        self.assertNotIn("report", json.loads((home / "out.json").read_text()))
        self.assertTrue((home / ur.GUARDS_FILENAME).exists())

    def test_writes_are_ordered_report_then_guards_then_ledger(self):
        home = Path(self.tmp.name)
        order = []
        real = ur.write_json_atomically

        def spy(path, doc):
            order.append(path.name)
            if path.name == ur.LEDGER_FILENAME:
                raise OSError("disk full")
            return real(path, doc)

        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW), mock.patch.object(ur, "write_json_atomically", spy):
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                with self.assertRaises(OSError):
                    ur.main(["--full", "--scope-projects", PROJECT, "--output", str(home / "out.json")])
        self.assertEqual(order, ["out.json", ur.GUARDS_FILENAME, ur.LEDGER_FILENAME])
        self.assertTrue((home / ur.REPORTS_SUBDIR / ur.LATEST_REPORT_LINK).exists())
        self.assertEqual([p.name for p in (home / ur.REPORTS_SUBDIR).glob("*Z.md")], ["20261008T180000Z.md"])
        self.assertTrue((home / ur.GUARDS_FILENAME).exists())
        self.assertFalse((home / ur.LEDGER_FILENAME).exists())

    def test_main_dry_run_prints_but_writes_nothing(self):
        home = Path(self.tmp.name)
        with mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "now_utc", lambda: NOW):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                rc = ur.main(["--project", PROJECT, "--dry-run", "--report", str(home / "r.md")])
        self.assertEqual(rc, 0)
        self.assertIn(f"### 2 — {SEEDED} — `{INFERENCE}`", out.getvalue())
        self.assertFalse((home / "r.md").exists())
        self.assertFalse((home / ur.LEDGER_FILENAME).exists())

    def test_bad_since_is_a_usage_error(self):
        with mock.patch.object(ur, "default_run", FakeFleet()):
            with redirect_stderr(io.StringIO()) as err:
                rc = ur.main(["--project", PROJECT, "--since", "yesterday", "--no-report"])
        self.assertEqual(rc, 2)
        self.assertIn("--since takes", err.getvalue())


class ChecksRunTest(unittest.TestCase):
    """Every cluster row carries the SOP's `checks_run`, copied from the reads
    that ran rather than retyped by the worker."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def collect(self, fleet=None, now=NOW, session=None, **overrides):
        fleet = fleet or FakeFleet()
        session = FakeSession() if session is None else session
        with redirect_stderr(io.StringIO()):
            return ur.collect(args(**overrides), run=fleet, now=now, session=session), fleet

    def test_a_reviewed_cluster_carries_every_check_with_the_read_that_ran_it(self):
        result, _ = self.collect()
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual([c["check"] for c in seeded["commands"]], [check for check, _ in ur.CHECK_READS])
        by_check = {c["check"]: c["command"] for c in seeded["commands"]}
        operations = by_check[ur.CHECK_OPERATION_FAILED]
        self.assertTrue(operations.startswith(f"gcloud container operations list --project {PROJECT} --filter "), operations)
        self.assertIn("UPGRADE_MASTER OR UPGRADE_NODES", operations)
        self.assertIn("endTime>=2026-09-24T18:00:00Z OR status!=DONE", operations)
        pods = by_check[ur.CHECK_BROKE_WORKLOAD]
        self.assertEqual(pods, f"KUBECONFIG={self.tmp.name}/.kubeconfigs/kubeconfig_{PROJECT}_seeded-a_{LOCATION}.yaml {ur.paged_command_text(['pods'])}")
        self.assertTrue(by_check[ur.CHECK_NODE_BROKEN].endswith(" " + ur.paged_command_text(["nodes"])))
        for check in (ur.CHECK_SYMPTOM_TENTATIVE, ur.CHECK_SYMPTOM_UNCLASSIFIED, ur.CHECK_SYMPTOM_PREDATES):
            self.assertEqual(by_check[check], pods)
        self.assertEqual([check for check, _ in ur.CHECK_READS], [ur.CHECK_OPERATION_FAILED, ur.CHECK_BROKE_WORKLOAD, ur.CHECK_NODE_BROKEN, ur.CHECK_SYMPTOM_TENTATIVE, ur.CHECK_SYMPTOM_UNCLASSIFIED, ur.CHECK_SYMPTOM_PREDATES, ur.CHECK_LOG_VOLUME])

    def test_a_failed_read_drops_the_checks_it_backs(self):
        result, _ = self.collect(FakeFleet(kubectl_fail={("seeded-a", "pods")}))
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual([c["check"] for c in seeded["commands"]], [ur.CHECK_OPERATION_FAILED, ur.CHECK_NODE_BROKEN, ur.CHECK_LOG_VOLUME])
        self.assertIn("pods", seeded["partial"])

    def test_an_unreadable_cluster_carries_the_listing_backed_check_alone(self):
        # Its credentials failed, but the project's operations listing answered: the operation check
        # ran for it; with the listing failed too, nothing did.
        result, _ = self.collect(FakeFleet(broken={"seeded-a"}))
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual([c["check"] for c in seeded["commands"]], [ur.CHECK_OPERATION_FAILED])
        unread, _ = self.collect(FakeFleet(broken={"seeded-a"}, ops_fail={PROJECT}), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        seeded = next(r for r in unread["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual(seeded["commands"], [])

    def test_an_unchanged_cluster_is_backed_by_the_listing_and_its_re_check(self):
        self.collect()
        second, _ = self.collect()
        rows = {u["cluster"]: u for u in second["unchanged"]}
        self.assertEqual(set(rows), {GEMMA, SEEDED})
        for row in rows.values():
            by_check = {c["check"]: c["command"] for c in row["commands"]}
            self.assertEqual(list(by_check), [check for check, _ in ur.CHECK_READS])
            self.assertTrue(by_check[ur.CHECK_OPERATION_FAILED].startswith("gcloud container operations list"))
            # A full run refreshes every fleet cluster's pods, so the checks that read pods name that read.
            self.assertIn(" " + ur.paged_command_text(["pods"]), by_check[ur.CHECK_SYMPTOM_TENTATIVE])
            self.assertIn(" " + ur.paged_command_text(["nodes"]), by_check[ur.CHECK_NODE_BROKEN])

    def test_an_unchanged_cluster_whose_recheck_read_failed_drops_the_checks_it_backs(self):
        self.collect()
        second, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        row = next(u for u in second["unchanged"] if u["cluster"] == SEEDED)
        # The listing backs a check whose read did not run, never one whose read ran and failed.
        self.assertEqual([c["check"] for c in row["commands"]], [ur.CHECK_OPERATION_FAILED, ur.CHECK_NODE_BROKEN, ur.CHECK_LOG_VOLUME])
        self.assertEqual([c["check"] for c in row["checks_unevaluated"]], [ur.CHECK_BROKE_WORKLOAD, ur.CHECK_SYMPTOM_TENTATIVE, ur.CHECK_SYMPTOM_UNCLASSIFIED, ur.CHECK_SYMPTOM_PREDATES])
        self.assertTrue(all(c["reason"] == "pods read failed" for c in row["checks_unevaluated"]))
        self.assertTrue(row["limitations"].startswith("reads that failed: pods:"))
        other = next(u for u in second["unchanged"] if u["cluster"] == GEMMA)
        self.assertEqual((other["checks_unevaluated"], "limitations" in other), ([], False))

    def test_a_scoped_unchanged_cluster_without_guards_is_backed_by_the_listing_alone(self):
        # A scoped run re-reads an unchanged cluster only for the guards it holds; with
        # none, the listing that found no upgrade is the one command behind every check.
        self.collect()
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, ur.empty_guards())
        second, fleet = self.collect(FakeFleet(clusters=[cluster_doc("gemma-gpu-upgraded")]), full=False)
        self.assertEqual([u["cluster"] for u in second["unchanged"]], [GEMMA])
        commands = {c["check"]: c["command"] for c in second["unchanged"][0]["commands"]}
        self.assertEqual(set(commands), {check for check, _ in ur.CHECK_READS})
        self.assertEqual(set(commands.values()), {commands[ur.CHECK_OPERATION_FAILED]})
        self.assertTrue(commands[ur.CHECK_OPERATION_FAILED].startswith("gcloud container operations list"))
        self.assertFalse(any(c[0] == "kubectl" for c in fleet.calls))

    def test_a_failed_operations_listing_vouches_for_no_operation_check(self):
        # One 429 on `operations list` must not publish upgrade-operation-failed as run.
        result, _ = self.collect(FakeFleet(ops_fail={PROJECT}))
        self.assertEqual(result["operations_unread"], [PROJECT])
        self.assertTrue(any(e.startswith(f"{PROJECT}: gcloud container operations") for e in result["failed_reads"]))
        for review in result["reviews"]:
            checks = [c["check"] for c in review["commands"]]
            self.assertNotIn(ur.CHECK_OPERATION_FAILED, checks)
            self.assertIn(ur.CHECK_BROKE_WORKLOAD, checks)
        # The next run, with the listing still failing: unchanged rows carry only what a re-read backs.
        second, _ = self.collect(FakeFleet(ops_fail={PROJECT}))
        for row in second["unchanged"]:
            checks = [c["check"] for c in row["commands"]]
            self.assertNotIn(ur.CHECK_OPERATION_FAILED, checks)
            self.assertTrue(all(" kubectl get " in c["command"] for c in row["commands"]))
        # An unchanged row names the listing that failed: the operation check is unevaluated and the
        # failed listing is a limitation, as on a review.
        for row in second["unchanged"]:
            self.assertIn({"check": ur.CHECK_OPERATION_FAILED, "reason": "operations read failed"}, row["checks_unevaluated"])
            self.assertTrue(row["limitations"].startswith("reads that failed: gcloud container operations"), row["limitations"])
        # And a scoped run of a cluster with no guard to re-read carries no command at all, and still
        # says why the operation check did not run.
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, ur.empty_guards())
        third, _ = self.collect(FakeFleet(clusters=[cluster_doc("gemma-gpu-upgraded")], ops_fail={PROJECT}), full=False)
        self.assertEqual([(u["cluster"], u["commands"]) for u in third["unchanged"]], [(GEMMA, [])])
        [row] = third["unchanged"]
        self.assertEqual(row["checks_unevaluated"], [{"check": ur.CHECK_OPERATION_FAILED, "reason": "operations read failed"}])
        self.assertIn("gcloud container operations", row["limitations"])

    def test_a_review_with_no_answered_read_carries_the_operation_check_alone(self):
        every_read = {("seeded-a", key) for key in READS["seeded-a"]}
        result, _ = self.collect(FakeFleet(kubectl_fail=every_read))
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual((seeded["answered"], [c["check"] for c in seeded["commands"]]), ([], [ur.CHECK_OPERATION_FAILED]))
        self.assertEqual(seeded["partial"], list(ur.CORE_READS))


class ManifestTest(unittest.TestCase):
    """The collector manifest speaks the fleet-audit `finish` contract: it is
    accepted by `load_manifest`, survives `cross_check_manifest` against the
    document the SOP would write, and its held guards are what `finish`
    still flags."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        scratch = self.home / "scratch"
        scratch.mkdir()
        self.env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name, "FLEET_AUDIT_SCRATCH_DIR": str(scratch)})
        self.env.start()
        import audit_report

        self.audit_report = audit_report
        # `SCRATCH_DIR` is bound at import; the run record a real `start` writes there
        # must not reach this suite.
        self.scratch = mock.patch.object(audit_report, "SCRATCH_DIR", str(scratch))
        self.scratch.start()

    def tearDown(self):
        self.scratch.stop()
        self.env.stop()
        self.tmp.cleanup()

    def collect(self, fleet=None, now=NOW, session=None, **overrides):
        fleet = fleet or FakeFleet()
        session = FakeSession() if session is None else session
        overrides.setdefault("manifest_file", str(self.home / "manifest.json"))
        with redirect_stderr(io.StringIO()):
            return ur.collect(args(**overrides), run=fleet, now=now, session=session), fleet

    def document_from(self, manifest):
        """The findings document the SOP writes from this manifest: every
        collected target in scope.clusters with the manifest's checks_run,
        every other target skipped, every candidate a finding."""
        clusters, skipped, findings = [], [], []
        for entry in manifest["clusters"]:
            if entry["outcome"] == ur.MANIFEST_OUTCOME_COLLECTED:
                cluster = {"name": entry["name"], "checks_run": [{"check": c["check"], "command": c["command"]} for c in entry["commands"]]}
                if entry.get("limitations"):
                    cluster["limitations"] = entry["limitations"]
                clusters.append(cluster)
                findings.extend({"check": c["check"], "cluster": c["cluster"], "namespace": c["namespace"], "object": c["object"]} for c in entry["candidates"])
            elif entry["outcome"] != ur.MANIFEST_OUTCOME_OUT_OF_SCOPE:
                skipped.append({"cluster": entry["name"], "reason": entry["error"]})
        return {"audit": ur.AUDIT_ID, "scope": {"clusters": clusters, "skipped": skipped}, "findings": findings}


    def test_assemble_takes_the_collectors_manifest_as_draft_does(self):
        # The persona's one-step route for this audit: `assemble --manifest-file`
        # on what the collector wrote gives draft's document and passes
        # `finish --assembled`'s check.
        result, _ = self.collect()
        path = Path(result["manifest_path"])
        manifest = json.loads(path.read_text())
        self.assertTrue(any(e.get("candidates") for e in manifest["clusters"]), "no candidate to carry")
        out = self.home / "findings.json"
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            rc = self.audit_report.main(["assemble", "--audit", ur.AUDIT_ID, "--manifest-file", str(path), "--out", str(out)])
        self.assertEqual(rc, 0, err.getvalue())
        document = json.loads(out.read_text())
        drafted = self.audit_report.draft_findings(manifest, ur.AUDIT_ID)
        self.assertEqual({k: v for k, v in document.items() if k in drafted}, drafted)
        self.assertTrue(document["findings"])
        self.audit_report.check_assembled(str(out))

    def test_manifest_is_the_finish_contract(self):
        result, _ = self.collect()
        path = Path(result["manifest_path"])
        manifest = self.audit_report.load_manifest(str(path), ur.AUDIT_ID)
        self.assertEqual((manifest["version"], manifest["audit"], manifest["started_at"], manifest["finished_at"]), (ur.MANIFEST_VERSION, ur.AUDIT_ID, "2026-10-08T18:00:00Z", "2026-10-08T18:00:00Z"))
        self.assertEqual(len(manifest["checks_revision"]), ur.REVISION_DIGEST_CHARS)
        self.assertEqual([(c["name"], c["outcome"]) for c in manifest["clusters"]], [(GEMMA, "collected"), (SEEDED, "collected")])
        seeded = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        self.assertEqual([c["check"] for c in seeded["commands"]], [check for check, _ in ur.CHECK_READS])
        self.assertTrue(all(c["rc"] == 0 for c in seeded["commands"]))
        checks = {c["check"]: c for c in seeded["candidates"]}
        self.assertEqual(checks[ur.CHECK_BROKE_WORKLOAD]["severity"], ur.MANIFEST_SEVERITY_MAJOR)
        self.assertEqual({c["severity"] for c in seeded["candidates"] if c["check"] != ur.CHECK_BROKE_WORKLOAD}, {ur.MANIFEST_SEVERITY_MINOR})
        unclassified = next(c for c in seeded["candidates"] if c["check"] == ur.CHECK_SYMPTOM_UNCLASSIFIED)
        self.assertEqual((unclassified["namespace"], unclassified["object"]), ("seeded-stall", "Deployment/inventory-api"))
        self.assertEqual(unclassified["impact"], ur.UNCLASSIFIED_MITIGATION_TEXT)
        self.assertTrue(unclassified["command"].endswith(" " + ur.paged_command_text(["pods"])))
        budget = next(c for c in seeded["candidates"] if c["object"] == "PodDisruptionBudget/inference-server")
        self.assertEqual((budget["check"], budget["severity"], budget["namespace"]), (ur.CHECK_BROKE_WORKLOAD, ur.MANIFEST_SEVERITY_MAJOR, "seeded-capacity"))
        self.assertIn(f"Mitigate before: {ur.BUDGET_DOWNSTREAM_MITIGATE_BEFORE}", budget["impact"])
        self.assertNotIn("Give the budget room", budget["impact"])
        self.assertEqual(seeded["facts"]["versions_after"]["control_plane"], "1.35.8-gke.1380001")
        self.assertEqual(len(seeded["facts"]["operations"]), 4)
        self.assertEqual(manifest["partial"], False)
        self.assertEqual(manifest["still_flagged"], [])
        # The ids `finish` derives from the candidates are the ones the SOP's findings get.
        for candidate in seeded["candidates"]:
            self.assertEqual(self.audit_report.derive_finding_id(candidate), self.audit_report.derive_finding_id({k: candidate[k] for k in ("check", "cluster", "namespace", "object")}))
        self.assertIsNone(self.audit_report.cross_check_manifest(self.document_from(manifest), manifest))

    def test_cross_check_rejects_what_the_manifest_says_did_not_happen(self):
        # Unreachable: its credentials failed and its project's operations listing failed too, so no
        # read of it answered (with the listing answered the entry is collected on that one check).
        result, _ = self.collect(FakeFleet(broken=["gemma-gpu-upgraded"], ops_fail=[PROJECT]))
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        gemma = next(c for c in manifest["clusters"] if c["name"] == GEMMA)
        self.assertEqual(gemma["outcome"], ur.MANIFEST_OUTCOME_UNREACHABLE)
        self.assertIn("get-credentials rc=1", gemma["error"])
        document = self.document_from(manifest)
        self.assertEqual([s["cluster"] for s in document["scope"]["skipped"]], [GEMMA])
        self.audit_report.cross_check_manifest(document, manifest)
        # A collected target dropped from the document.
        without_seeded = {**document, "scope": {"clusters": [], "skipped": document["scope"]["skipped"]}}
        with self.assertRaises(self.audit_report.ValidationError):
            self.audit_report.cross_check_manifest(without_seeded, manifest)
        # An unreachable target neither skipped nor listed.
        unaccounted = {**document, "scope": {"clusters": document["scope"]["clusters"], "skipped": []}}
        with self.assertRaises(self.audit_report.ValidationError):
            self.audit_report.cross_check_manifest(unaccounted, manifest)
        # A check claimed with no command behind it.
        claimed = json.loads(json.dumps(document))
        claimed["scope"]["clusters"][0]["checks_run"].append({"check": "made-up-check", "command": "true"})
        with self.assertRaises(self.audit_report.ValidationError):
            self.audit_report.cross_check_manifest(claimed, manifest)

    def test_failed_reads_are_unevaluated_checks_and_a_partial_manifest(self):
        result, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]))
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        seeded = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        self.assertEqual(seeded["outcome"], ur.MANIFEST_OUTCOME_COLLECTED)
        self.assertEqual([c["check"] for c in seeded["commands"]], [ur.CHECK_OPERATION_FAILED, ur.CHECK_NODE_BROKEN, ur.CHECK_LOG_VOLUME])
        self.assertEqual({c["check"] for c in seeded["checks_unevaluated"]}, {ur.CHECK_BROKE_WORKLOAD, ur.CHECK_SYMPTOM_TENTATIVE, ur.CHECK_SYMPTOM_UNCLASSIFIED, ur.CHECK_SYMPTOM_PREDATES})
        self.assertTrue(seeded["limitations"].startswith("reads that failed: pods:"))
        self.assertTrue(manifest["partial"])
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        # The same on a re-checked cluster: a full run, then a week on the pods read fails in the
        # re-check. Every failure guard needed it: held, no candidate, the pods-backed checks
        # unevaluated and out of `checks_run` (the listing does not back them), the run partial.
        self.collect(now=datetime(2026, 10, 9, 18, 0, tzinfo=timezone.utc))
        later, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(later["manifest_path"]).read_text())
        seeded = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        self.assertEqual((seeded["outcome"], seeded["facts"]["status"]), (ur.MANIFEST_OUTCOME_COLLECTED, "unchanged"))
        self.assertEqual([c["check"] for c in seeded["commands"]], [ur.CHECK_OPERATION_FAILED, ur.CHECK_NODE_BROKEN, ur.CHECK_LOG_VOLUME])
        self.assertEqual({c["check"] for c in seeded["checks_unevaluated"]}, {ur.CHECK_BROKE_WORKLOAD, ur.CHECK_SYMPTOM_TENTATIVE, ur.CHECK_SYMPTOM_UNCLASSIFIED, ur.CHECK_SYMPTOM_PREDATES})
        self.assertTrue(seeded["limitations"].startswith("reads that failed: pods:"))
        self.assertEqual(seeded["candidates"], [])
        self.assertEqual([h for h in manifest["still_flagged"] if h["cluster"] == SEEDED], [])
        self.assertTrue(manifest["partial"])
        held = [g for g in later["guards"] if g["cluster"] == SEEDED and g["kind"] == ur.GUARD_KIND_FAILURE and g["entry"] != 1]
        self.assertTrue(held)
        # Held as they stood: last seen by the full run, no review counted.
        self.assertTrue(all(g["last_seen"] == "2026-10-09T18:00:00Z" for g in held))
        # The budget guard's keep rule read pdbs, which answered: refreshed, but its check's own
        # read (pods) failed, so it emits no candidate either.
        [budget] = [g for g in later["guards"] if g["cluster"] == SEEDED and g["entry"] == 1 and g["kind"] == ur.GUARD_KIND_FAILURE]
        self.assertEqual(budget["last_seen"], "2026-10-15T18:00:00Z")
        self.assertTrue(any(w["kind"] == ur.INCIDENT_STALE_GUARD and w["cluster"] == SEEDED for w in later["sections"]["warnings"]))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_failed_listing_and_upgrading_clusters_are_gate_failed(self):
        self.collect(scope_projects=f"{PROJECT},other-project")
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        other = "other-project/us-central1-a/elsewhere"
        ledger["clusters"][other] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        ops = copy.deepcopy(OPERATIONS)
        running = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"])
        running["status"], running["endTime"] = "RUNNING", None
        result, _ = self.collect(FakeFleet(list_fail=["other-project"], operations=ops), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), scope_projects=f"{PROJECT},other-project")
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        by_name = {c["name"]: c for c in manifest["clusters"]}
        self.assertEqual(by_name[other]["outcome"], ur.MANIFEST_OUTCOME_GATE_FAILED)
        self.assertIn("listing failed", by_name[other]["error"])
        # Mid-window the run read nothing on it: a skipped target with the operation in flight as
        # its error, no candidate (nothing was observed), so `finish` holds the stream's findings on
        # it rather than resolving them; that costs a partial run.
        seeded = by_name[SEEDED]
        self.assertEqual(seeded["outcome"], ur.MANIFEST_OUTCOME_GATE_FAILED)
        self.assertIn("upgrading now", seeded["error"])
        self.assertNotIn("candidates", seeded)
        self.assertNotIn("checks_not_applicable", seeded)
        self.assertEqual([h for h in manifest["still_flagged"] if h["cluster"] == SEEDED], [])
        self.assertTrue(manifest["partial"])
        document = self.document_from(manifest)
        self.assertIn(SEEDED, {s["cluster"] for s in document["scope"]["skipped"]})
        self.audit_report.cross_check_manifest(document, manifest)
        # One cluster mid-window alone still makes the run partial: a cluster nobody read.
        alone, _ = self.collect(FakeFleet(operations=ops), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(alone["manifest_path"]).read_text())
        self.assertTrue(manifest["partial"])
        self.assertEqual([(c["name"], c["outcome"]) for c in manifest["clusters"]], [(GEMMA, ur.MANIFEST_OUTCOME_COLLECTED), (SEEDED, ur.MANIFEST_OUTCOME_GATE_FAILED)])
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_held_guards_are_still_flagged_candidates(self):
        reads = {**READS["seeded-a"], "events": READS["seeded-a"]["events"] + [event("FailedAttachVolume", "AttachVolume.Attach failed for volume pv-1", name="inference-server-778b78fdb8-zzzzz", namespace="seeded-capacity")]}
        with mock.patch.dict(READS, {"seeded-a": reads}):
            self.collect()
        # The first run filed inference-server as an Error (`upgrade-broke-workload`); its guards,
        # the event-only attach one among them, carry that check. The second run re-observes the
        # pod guard, and the event guard through its object still failing: one candidate under the
        # original check, a Warning, with each guard's persistence, so the harness holds the
        # finding by its own id.
        second, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        [held] = [h for h in manifest["still_flagged"] if h["object"] == "Deployment/inference-server"]
        self.assertEqual((held["check"], held["cluster"], held["namespace"], held["guards"]), (ur.CHECK_BROKE_WORKLOAD, SEEDED, "seeded-capacity", [ur.guard_id(SEEDED, 2, INFERENCE), ur.guard_id(SEEDED, 19, INFERENCE)]))
        seeded = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        self.assertEqual(seeded["outcome"], ur.MANIFEST_OUTCOME_COLLECTED)
        [candidate] = [c for c in seeded["candidates"] if c["object"] == "Deployment/inference-server"]
        self.assertEqual((candidate["check"], candidate["severity"], candidate["entries"]), (ur.CHECK_BROKE_WORKLOAD, ur.MANIFEST_SEVERITY_MINOR, "2, 19"))
        self.assertEqual(candidate["persistence"], ["persists since 2026-10-08T18:00:00Z, 2 review(s)", "persists since 2026-10-08T18:00:00Z, 2 review(s)"])
        self.assertNotIn("not_recheckable", candidate)
        self.assertTrue(candidate["excerpt"].startswith(f"guard {ur.guard_id(SEEDED, 2, INFERENCE)} persists since 2026-10-08T18:00:00Z, 2 review(s): "))
        self.assertTrue(candidate["command"].endswith(" " + ur.paged_command_text(["pods"])))
        # `finish` spells the set the way the ledger spells ids: derived, then clipped; the id is the
        # first run's finding id, so the finding is held, not resolved and refiled.
        held_id = self.audit_report.published_id(held)
        self.assertIn(held_id, self.audit_report.collector_flagged_ids(manifest))
        self.assertIn(held_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        self.assertEqual(held_id, self.audit_report.published_id({"check": ur.CHECK_BROKE_WORKLOAD, "cluster": SEEDED, "namespace": "seeded-capacity", "object": "Deployment/inference-server"}))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_error_from_the_after_upgrade_route_is_filed_major_by_the_next_full_run(self):
        # Sunday's full run, then a pool upgrade on Tuesday that displaces a new replica: the
        # after-upgrade wake files it as an Error (`major`) and writes its guard. The next Sunday
        # reviews the cluster on the operation's end time, grades the row against the stored set
        # (not recorded, created inside the window: new), files the same identity at `major`, and
        # the guard carries Tuesday's first_seen with two reviews; the operation line says the
        # after-upgrade route reviewed it already.
        self.collect()
        tuesday_op = copy.deepcopy(next(o for o in ops_for("seeded-a") if "pinned-inference-pool" in o["targetLink"]))
        tuesday_op.update(name="operation-tuesday", startTime="2026-10-13T16:30:00Z", endTime="2026-10-13T17:00:00Z")
        displaced = pod("web-5d8f9c7b6-abcde", namespace="seeded-capacity", scheduled_message="0/4 nodes are available: 1 Insufficient cpu, 3 node(s) didn't match Pod's node affinity/selector.", node_selector={"cloud.google.com/gke-nodepool": "pinned-inference-pool"})
        displaced["metadata"]["creationTimestamp"] = "2026-10-13T16:40:00Z"
        web = "seeded-capacity/Pod/web-5d8f9c7b6-abcde"
        identity = {"check": ur.CHECK_BROKE_WORKLOAD, "cluster": SEEDED, "namespace": "seeded-capacity", "object": "Pod/web-5d8f9c7b6-abcde"}
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [displaced]}}):
            tuesday, _ = self.collect(FakeFleet(operations=OPERATIONS + [tuesday_op]), now=datetime(2026, 10, 13, 17, 30, tzinfo=timezone.utc), full=False, after_upgrade=True)
            self.assertTrue(tuesday["scoped"])
            manifest = json.loads(Path(tuesday["manifest_path"]).read_text())
            [filed] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == identity["object"]]
            self.assertEqual((filed["check"], filed["severity"]), (ur.CHECK_BROKE_WORKLOAD, ur.MANIFEST_SEVERITY_MAJOR))
            self.assertEqual(self.audit_report.published_id(filed), self.audit_report.published_id(identity))
            guard = ur.guard_id(SEEDED, 2, web)
            self.assertEqual([(g["check"], g["reviews"], g["first_seen"]) for g in tuesday["guards"] if g["id"] == guard], [(ur.CHECK_BROKE_WORKLOAD, 1, "2026-10-13T17:30:00Z")])
            sunday, _ = self.collect(FakeFleet(operations=OPERATIONS + [tuesday_op]), now=datetime(2026, 10, 18, 18, 0, tzinfo=timezone.utc))
        review = next(r for r in sunday["reviews"] if r["cluster"] == SEEDED)
        [op] = review["what_happened"]["operations"]
        self.assertEqual(op["already_reviewed"]["route"], ur.ROUTE_AFTER_UPGRADE)
        self.assertIn(ur.ALREADY_REVIEWED_FORMAT.format(route=ur.ROUTE_AFTER_UPGRADE, at="2026-10-13T17:30:00Z"), ur.render_report(sunday))
        manifest = json.loads(Path(sunday["manifest_path"]).read_text())
        [again] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == identity["object"]]
        self.assertEqual((again["check"], again["severity"]), (ur.CHECK_BROKE_WORKLOAD, ur.MANIFEST_SEVERITY_MAJOR))
        # The incident's candidate is the object's one candidate and carries the guard's persistence.
        self.assertEqual(again["persistence"], ["persists since 2026-10-13T17:30:00Z, 2 review(s)"])
        self.assertTrue(again["excerpt"].endswith("persists since 2026-10-13T17:30:00Z, 2 review(s)"), again["excerpt"])
        self.assertEqual(len([c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == identity["object"]]), 1)
        self.assertEqual(self.audit_report.published_id(again), self.audit_report.published_id(identity))
        self.assertIn(web, [i["object"] for i in sunday["sections"]["errors"]])
        self.assertEqual([(g["check"], g["reviews"], g["first_seen"]) for g in sunday["guards"] if g["id"] == guard], [(ur.CHECK_BROKE_WORKLOAD, 2, "2026-10-13T17:30:00Z")])
        # The report's guard line carries the store's record, not this run's stamp.
        [line] = [l for l in ur.render_report(sunday).splitlines() if l.startswith(f"- guard `{guard}`")]
        self.assertTrue(line.endswith("first seen 2026-10-13T17:30:00Z, 2 review(s)"), line)
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_a_regraded_incident_moves_the_finding_identity_once(self):
        # inference-server is an Error on the first run (`upgrade-broke-workload`). The cluster upgrades
        # again with the symptom standing: the review grades it as predating the upgrade and files it
        # under `symptom-predates-upgrade`. One finding per object: the new candidate carries the new
        # check, no held candidate rides beside it under the old one, the guard follows, and the next
        # unchanged run holds it under the new check alone.
        first, _ = self.collect()
        guard = ur.guard_id(SEEDED, 2, INFERENCE)
        self.assertEqual([g["check"] for g in first["guards"] if g["id"] == guard], [ur.CHECK_BROKE_WORKLOAD])
        bumped = cluster_doc("seeded-a")
        bumped["currentMasterVersion"] = "1.36.4-gke.1247000"
        master = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_MASTER" and "/clusters/seeded-a" in o["targetLink"]))
        master.update(name="operation-second-master", startTime="2026-10-15T09:00:00Z", endTime="2026-10-15T09:10:00Z")
        fleet = FakeFleet(clusters=[bumped, cluster_doc("gemma-gpu-upgraded")], operations=OPERATIONS + [master])
        second, _ = self.collect(fleet, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        review = next(r for r in second["reviews"] if r["cluster"] == SEEDED)
        self.assertTrue(next(i for i in second["sections"]["warnings"] if i["object"] == INFERENCE)["predates_upgrade"])
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        seeded = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        inference = [c for c in seeded["candidates"] if c["object"] == "Deployment/inference-server"]
        self.assertEqual([(c["check"], c["severity"], c.get("persistence")) for c in inference], [(ur.CHECK_SYMPTOM_PREDATES, ur.MANIFEST_SEVERITY_MINOR, ["persists since 2026-10-08T18:00:00Z, 2 review(s)"])])
        self.assertEqual([h for h in manifest["still_flagged"] if h["object"] == "Deployment/inference-server"], [])
        self.assertEqual([(g["check"], g["reviews"]) for g in second["guards"] if g["id"] == guard], [(ur.CHECK_SYMPTOM_PREDATES, 2)])
        ids = [self.audit_report.derive_finding_id(f) for f in self.document_from(manifest)["findings"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        # Unchanged a week on: the held candidate rides under the new check only.
        third, _ = self.collect(fleet, now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(third["manifest_path"]).read_text())
        seeded = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        held = [c for c in seeded["candidates"] if c["object"] == "Deployment/inference-server"]
        self.assertEqual([(c["check"], c["persistence"]) for c in held], [(ur.CHECK_SYMPTOM_PREDATES, ["persists since 2026-10-08T18:00:00Z, 3 review(s)"])])
        self.assertEqual([h["check"] for h in manifest["still_flagged"] if h["object"] == "Deployment/inference-server"], [ur.CHECK_SYMPTOM_PREDATES])

    def test_persisting_guard_keeps_its_check_id_and_a_cleared_guard_emits_nothing(self):
        # payments-api's entry-14 guard (pod-sourced, a Warning) persists through two re-checks under
        # `upgrade-symptom-tentative` with its review count; once the pods are healthy the re-check
        # clears it and the manifest emits nothing for it, so the harness resolves the finding.
        first, _ = self.collect()
        first_manifest = json.loads(Path(first["manifest_path"]).read_text())
        [filed] = [c for c in next(e for e in first_manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == "Deployment/payments-api"]
        filed_id = self.audit_report.published_id(filed)
        self.assertEqual(filed["check"], ur.CHECK_SYMPTOM_TENTATIVE)
        guard = ur.guard_id(SEEDED, 14, PAYMENTS)
        self.assertEqual([(g["check"], g["reviews"]) for g in first["guards"] if g["id"] == guard], [(ur.CHECK_SYMPTOM_TENTATIVE, 1)])
        for week, reviews in ((15, 2), (22, 3)):
            run, _ = self.collect(now=datetime(2026, 10, week, 18, 0, tzinfo=timezone.utc))
            manifest = json.loads(Path(run["manifest_path"]).read_text())
            [candidate] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == "Deployment/payments-api"]
            self.assertEqual((candidate["check"], candidate["severity"], candidate["persistence"]), (ur.CHECK_SYMPTOM_TENTATIVE, ur.MANIFEST_SEVERITY_MINOR, [f"persists since 2026-10-08T18:00:00Z, {reviews} review(s)"]))
            self.assertEqual(self.audit_report.published_id(candidate), filed_id)
            self.assertIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
            self.assertEqual([(g["check"], g["reviews"]) for g in run["guards"] if g["id"] == guard], [(ur.CHECK_SYMPTOM_TENTATIVE, reviews)])
            self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        healthy = [p for p in READS["seeded-a"]["pods"] if "payments-api" not in p["metadata"]["name"]]
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": healthy}}):
            cleared, _ = self.collect(now=datetime(2026, 10, 29, 18, 0, tzinfo=timezone.utc))
        self.assertNotIn(guard, {g["id"] for g in cleared["guards"]})
        manifest = json.loads(Path(cleared["manifest_path"]).read_text())
        self.assertEqual([c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == "Deployment/payments-api"], [])
        self.assertNotIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        self.assertNotIn(filed_id, self.audit_report.collector_flagged_ids(manifest))

    def test_every_collected_entry_carries_the_seven_checks_the_roster_reads(self):
        # The contract main's `coverage_gaps` reads: every `scope.clusters` entry is measured against
        # the stream's roster, and a check in neither `checks_run` nor `checks_not_applicable` is a
        # gap. A reviewed cluster carries all seven with the read that decided each. An unchanged
        # cluster carries all seven too: the operations listing that found no upgrade, with the
        # cluster's versions, answers every check that asks what the upgrade did, and a check whose
        # read the re-check made is backed by that read instead. The roster is `CHECK_READS`; until
        # the SOP registers it in `AUDITS`, the test registers it the same way.
        roster = tuple(check for check, _ in ur.CHECK_READS)
        self.assertEqual(len(roster), 7)
        spec = self.audit_report.AuditSpec("Upgrade retrospective", "upgrade_retrospective_sop.md", roster)
        first, _ = self.collect()
        second, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(sorted(u["cluster"] for u in second["unchanged"]), [GEMMA, SEEDED])
        with mock.patch.dict(self.audit_report.AUDITS, {ur.AUDIT_ID: spec}):
            for label, run in (("reviewed", first), ("unchanged", second)):
                with self.subTest(label):
                    manifest = json.loads(Path(run["manifest_path"]).read_text())
                    self.assertEqual([c["outcome"] for c in manifest["clusters"]], [ur.MANIFEST_OUTCOME_COLLECTED] * 2)
                    for entry in manifest["clusters"]:
                        self.assertEqual([c["check"] for c in entry["commands"]], list(roster))
                        self.assertNotIn("checks_unevaluated", entry)
                        self.assertNotIn("limitations", entry)
                    self.assertEqual(self.audit_report.coverage_gaps(self.document_from(manifest)), [])
                    self.assertFalse(manifest["partial"])
            seeded = next(c for c in json.loads(Path(second["manifest_path"]).read_text())["clusters"] if c["name"] == SEEDED)
            commands = {c["check"]: c["command"] for c in seeded["commands"]}
            self.assertTrue(commands[ur.CHECK_OPERATION_FAILED].startswith("gcloud container operations list"))
            self.assertIn(" " + ur.paged_command_text(["pods"]), commands[ur.CHECK_BROKE_WORKLOAD])
            self.assertIn(" " + ur.paged_command_text(["nodes"]), commands[ur.CHECK_NODE_BROKEN])
            # A read that ran and failed is the gap `coverage_gaps` names: the four pod checks leave
            # `checks_run`, the read is the limitation, and the run is partial.
            third, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
            manifest = json.loads(Path(third["manifest_path"]).read_text())
            [gap] = self.audit_report.coverage_gaps(self.document_from(manifest))
            self.assertTrue(gap.startswith(f"{SEEDED}: partially audited — 4 of 7 applicable checks did not run ({ur.CHECK_BROKE_WORKLOAD}, "), gap)
            self.assertIn("reads that failed: pods", gap)
            self.assertTrue(manifest["partial"])

    def test_a_guard_keeps_its_id_first_seen_and_reviews_across_a_run_that_did_not_read_it(self):
        # Sunday 1 files the entry-1 finding on inference-server's budget. Sunday 2 the pdbs read
        # fails: the guard is held as it stands, no candidate for it, the read is a limitation and the
        # run is partial, so `finish` resolves nothing and the entry leaves the ledger body for the
        # week. Sunday 3 reads: the candidate returns under Sunday 1's id with the first-seen date
        # and the review count the gap did not move.
        budget = "seeded-capacity/PodDisruptionBudget/inference-server"
        identity = {"check": ur.CHECK_BROKE_WORKLOAD, "cluster": SEEDED, "namespace": "seeded-capacity", "object": "PodDisruptionBudget/inference-server"}
        guard = ur.guard_id(SEEDED, 1, budget)
        first, _ = self.collect()
        manifest = json.loads(Path(first["manifest_path"]).read_text())
        [filed] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == identity["object"]]
        self.assertEqual((filed["check"], filed["severity"]), (ur.CHECK_BROKE_WORKLOAD, ur.MANIFEST_SEVERITY_MAJOR))
        filed_id = self.audit_report.published_id(filed)
        self.assertEqual(filed_id, self.audit_report.published_id(identity))
        self.assertEqual([(g["first_seen"], g["reviews"]) for g in first["guards"] if g["id"] == guard], [("2026-10-08T18:00:00Z", 1)])
        second, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pdbs")]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual(recheck["held"][guard], ["pdbs"])
        self.assertTrue(all(missing == ["pdbs"] for missing in recheck["held"].values()), recheck["held"])
        self.assertEqual([(g["first_seen"], g["reviews"], g["last_seen"]) for g in second["guards"] if g["id"] == guard], [("2026-10-08T18:00:00Z", 1, "2026-10-08T18:00:00Z")])
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual(seeded["outcome"], ur.MANIFEST_OUTCOME_COLLECTED)
        self.assertEqual([c for c in seeded["candidates"] if c["object"] == identity["object"]], [])
        self.assertTrue(seeded["limitations"].startswith("reads that failed: pdbs:"), seeded["limitations"])
        self.assertTrue(manifest["partial"])
        self.assertNotIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        document = self.document_from(manifest)
        self.assertTrue(any(gap.startswith(f"{SEEDED}: partially audited") for gap in self.audit_report.coverage_gaps(document)))
        self.audit_report.cross_check_manifest(document, manifest)
        third, _ = self.collect(now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(third["manifest_path"]).read_text())
        [again] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == identity["object"]]
        self.assertEqual(self.audit_report.published_id(again), filed_id)
        self.assertEqual((again["check"], again["persistence"]), (ur.CHECK_BROKE_WORKLOAD, ["persists since 2026-10-08T18:00:00Z, 2 review(s)"]))
        self.assertIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        self.assertEqual([(g["first_seen"], g["reviews"]) for g in third["guards"] if g["id"] == guard], [("2026-10-08T18:00:00Z", 2)])
        self.assertFalse(manifest["partial"])
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_a_guard_keeps_its_record_across_a_sunday_its_cluster_was_upgrading(self):
        # The same gap with the cluster upgrading on Sunday 2: `gate-failed`, nothing read, no
        # candidate, the guard untouched (the ledger keeps Sunday 1 as its last run). Sunday 3 reviews
        # the cluster on the operation that ended and files the hold afresh, an Error under Sunday 1's
        # id with no persistence note; the guard carries its first-seen date and two reviews.
        budget = "seeded-capacity/PodDisruptionBudget/inference-server"
        identity = {"check": ur.CHECK_BROKE_WORKLOAD, "cluster": SEEDED, "namespace": "seeded-capacity", "object": "PodDisruptionBudget/inference-server"}
        guard = ur.guard_id(SEEDED, 1, budget)
        first, _ = self.collect()
        filed_id = self.audit_report.published_id(identity)
        self.assertIn(filed_id, self.audit_report.collector_flagged_ids(json.loads(Path(first["manifest_path"]).read_text())))
        running = copy.deepcopy(next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"]))
        running.update(name="operation-second-pinned", startTime="2026-10-15T16:00:00Z", endTime=None, status="RUNNING")
        second, _ = self.collect(FakeFleet(operations=OPERATIONS + [running]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual(seeded["outcome"], ur.MANIFEST_OUTCOME_GATE_FAILED)
        self.assertNotIn("candidates", seeded)
        self.assertTrue(manifest["partial"])
        self.assertNotIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        self.assertEqual([(g["first_seen"], g["reviews"], g["last_seen"]) for g in second["guards"] if g["id"] == guard], [("2026-10-08T18:00:00Z", 1, "2026-10-08T18:00:00Z")])
        done = {**running, "status": "DONE", "endTime": "2026-10-15T17:05:00Z"}
        third, _ = self.collect(FakeFleet(operations=OPERATIONS + [done]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(third["manifest_path"]).read_text())
        [again] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == identity["object"]]
        self.assertEqual(self.audit_report.published_id(again), filed_id)
        self.assertEqual((again["check"], again["severity"], again.get("persistence")), (ur.CHECK_BROKE_WORKLOAD, ur.MANIFEST_SEVERITY_MAJOR, ["persists since 2026-10-08T18:00:00Z, 2 review(s)"]))
        self.assertIn(SEEDED, [r["cluster"] for r in third["reviews"]])
        self.assertIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        self.assertEqual([(g["first_seen"], g["reviews"]) for g in third["guards"] if g["id"] == guard], [("2026-10-08T18:00:00Z", 2)])
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_a_raising_recheck_is_a_failed_read_of_every_kind_it_would_have_read(self):
        # The exception boundary around a re-check: the reads it would have made are failed reads,
        # so the unchanged row lists their checks as unevaluated, the listing backs the operation
        # check alone, the guards are held untouched with no candidate, and the run is partial, as
        # after a credentials failure, rather than every check claimed as run beside a limitation
        # saying none was evaluated.
        first, _ = self.collect()
        held = [g for g in first["guards"] if g["cluster"] == SEEDED]
        before = {g["id"]: (g["last_seen"], g["reviews"]) for g in held}

        def boom(*args, **kwargs):
            raise RuntimeError("planted")

        with mock.patch.object(ur, "collect_symptoms", boom):
            second, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        needed = ur.recheck_reads_needed(held, refresh=True)
        self.assertTrue({"pods", "nodes", "owners"} <= needed)
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertEqual((recheck["failed_reads"], recheck["cleared"], recheck["refreshed"], recheck["commands"]), (sorted(needed), [], [], {}))
        self.assertEqual(recheck["held"], {g["id"]: sorted(ur.recheck_reads_for(g)) for g in held})
        self.assertEqual(recheck["errors"], ["re-check failed: RuntimeError('planted')"])
        unevaluated = [check for check, read in ur.CHECK_READS if read in needed]
        self.assertEqual(len(unevaluated), 5)
        row = next(u for u in second["unchanged"] if u["cluster"] == SEEDED)
        self.assertEqual(([c["check"] for c in row["commands"]], [c["check"] for c in row["checks_unevaluated"]]), ([ur.CHECK_OPERATION_FAILED, ur.CHECK_LOG_VOLUME], unevaluated))
        self.assertIn("re-check failed: RuntimeError('planted')", row["limitations"])
        self.assertEqual({g["id"]: (g["last_seen"], g["reviews"]) for g in second["guards"] if g["cluster"] == SEEDED}, before)
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual((seeded["outcome"], [c["check"] for c in seeded["commands"]], seeded["candidates"]), (ur.MANIFEST_OUTCOME_COLLECTED, [ur.CHECK_OPERATION_FAILED, ur.CHECK_LOG_VOLUME], []))
        self.assertEqual([c["check"] for c in seeded["checks_unevaluated"]], unevaluated)
        self.assertTrue(manifest["partial"])
        self.assertEqual([h for h in manifest["still_flagged"] if h["cluster"] == SEEDED], [])
        self.assertIn(ur.RECHECK_HELD_FORMAT.format(count=len(held)), ur.render_report(second))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_a_failed_feeding_read_is_a_limitation_and_an_info_read_is_not(self):
        # The read map: budgets feed the pod checks, so a failed pdbs read on a review is a limitation
        # with no check unevaluated; the budget guard it could have shown is held unchanged with no
        # candidate, what the pods read shows is filed, and the run is partial. The webhooks read costs
        # Info alone: its failure is a "Reads that failed" line and nothing else.
        budget = "seeded-capacity/PodDisruptionBudget/inference-server"
        guard = ur.guard_id(SEEDED, 1, budget)
        first, _ = self.collect()
        before = next(g for g in first["guards"] if g["id"] == guard)["last_seen"]
        pinned = next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"])
        second_op = {**copy.deepcopy(pinned), "name": "operation-second-pinned", "startTime": "2026-10-15T16:00:00Z", "endTime": "2026-10-15T16:40:00Z"}
        pdbs_failed, _ = self.collect(FakeFleet(operations=OPERATIONS + [second_op], kubectl_fail=[("seeded-a", "pdbs")]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        review = next(r for r in pdbs_failed["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual(review["partial"], ["pdbs"])
        manifest = json.loads(Path(pdbs_failed["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual(seeded["outcome"], ur.MANIFEST_OUTCOME_COLLECTED)
        self.assertNotIn("checks_unevaluated", seeded)
        self.assertTrue(seeded["limitations"].startswith("reads that failed: pdbs:"), seeded["limitations"])
        self.assertEqual([c["check"] for c in seeded["commands"]], [check for check, _ in ur.CHECK_READS])
        self.assertEqual([g["last_seen"] for g in pdbs_failed["guards"] if g["id"] == guard], [before])
        objects = [c["object"] for c in seeded["candidates"]]
        self.assertNotIn("PodDisruptionBudget/inference-server", objects)
        self.assertIn("Deployment/inference-server", objects)
        self.assertTrue(manifest["partial"])
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        third_op = {**second_op, "name": "operation-third-pinned", "startTime": "2026-10-22T16:00:00Z", "endTime": "2026-10-22T16:40:00Z"}
        webhooks_failed, _ = self.collect(FakeFleet(operations=OPERATIONS + [second_op, third_op], kubectl_fail=[("seeded-a", "webhooks")]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        review = next(r for r in webhooks_failed["reviews"] if r["cluster"] == SEEDED)
        self.assertTrue(review["reviewed"])
        self.assertEqual(review["baseline"]["shape_reads_failed"], [e for e in review["read_errors"] if e.startswith("webhooks:")])
        self.assertTrue(any(line.startswith(f"{SEEDED}: webhooks:") for line in webhooks_failed["failed_reads"]))
        manifest = json.loads(Path(webhooks_failed["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertNotIn("limitations", seeded)
        self.assertNotIn("checks_unevaluated", seeded)
        self.assertFalse(manifest["partial"])
        self.assertIn(ur.INFO_FAILED_READS, ur.render_report(webhooks_failed))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_a_readiness_module_that_does_not_import_is_a_failed_webhooks_read(self):
        # Entry 7 grades the webhook configurations with the fleet-upgrade-verification readiness
        # module, loaded through collect.py. When it does not import, the webhooks read counts as
        # failed and costs Info alone: the review stands, its shape reads name the line, and the run
        # is neither limited nor partial.
        missing = ImportError("No module named 'upgrade_readiness'")
        with mock.patch("collect._upgrade_readiness", side_effect=missing):
            result, _ = self.collect()
        line = f"webhooks: {ur.READINESS_IMPORT_FAILED_TEXT.format(error=missing)}"
        review = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertTrue(review["reviewed"])
        self.assertIn(line, review["read_errors"])
        self.assertEqual(review["baseline"]["shape_reads_failed"], [line])
        self.assertIn(f"{SEEDED}: {line}", result["failed_reads"])
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertNotIn("limitations", seeded)
        self.assertNotIn("checks_unevaluated", seeded)
        self.assertFalse(manifest["partial"])
        self.assertIn(line, ur.render_report(result))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_an_empty_webhooks_read_needs_no_readiness_module(self):
        # A webhooks read that returned no configuration leaves entry 7 nothing to grade, so a
        # readiness module that does not import does not make it a failed read. The same module
        # failure on a read that returned a configuration does.
        missing = ImportError("No module named 'upgrade_readiness'")
        with mock.patch("collect._upgrade_readiness", side_effect=missing):
            self.assertIsNone(ur._webhook_read_error(ur.WEBHOOKS_READ, []))
            self.assertEqual(ur._webhook_read_error(ur.WEBHOOKS_READ, [{"kind": "ValidatingWebhookConfiguration"}]), ur.READINESS_IMPORT_FAILED_TEXT.format(error=missing))

    def test_an_operation_inside_the_settle_floor_holds_its_cluster_on_every_route(self):
        # The settle floor applies on every route: a cluster whose operation reached DONE less than
        # fifteen minutes before a full run is listed as settling with the upgrading clusters,
        # `gate-failed` in the manifest with nothing read and its last run unchanged; a forced
        # `--cluster` run inside the floor gets the same line; the full run fifteen minutes on reviews it.
        self.collect()
        pinned = next(o for o in OPERATIONS if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/pinned-inference-pool" in o["targetLink"])
        fresh = {**copy.deepcopy(pinned), "name": "operation-fresh", "startTime": "2026-10-15T17:40:00Z", "endTime": "2026-10-15T17:55:00Z"}
        later = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
        held_run, fleet = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=later)
        self.assertFalse(held_run["scoped"])
        self.assertEqual([r["cluster"] for r in held_run["reviews"]], [])
        self.assertEqual([(u["cluster"], u["operation"]["name"], u.get("settling"), u.get("waiting")) for u in held_run["upgrading"]], [(SEEDED, "operation-fresh", True, 0)])
        self.assertFalse(any("get-credentials" in c and "seeded-a" in c for c in fleet.calls))
        line = ur.SETTLING_LINE.format(cluster=SEEDED, operation="UPGRADE_NODES", target="pinned-inference-pool", end="2026-10-15T17:55:00Z", minutes=15)
        self.assertTrue(line.endswith("or the next full run"))
        self.assertIn("- " + line, ur.render_report(held_run))
        manifest = json.loads(Path(held_run["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual((seeded["outcome"], "candidates" in seeded, manifest["partial"]), (ur.MANIFEST_OUTCOME_GATE_FAILED, False, True))
        self.assertIn("under 15 min ago", seeded["error"])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]["last_run"], "2026-10-08T18:00:00Z")
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        forced, _ = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=later, cluster=[SEEDED], full=False)
        self.assertEqual(([r["cluster"] for r in forced["reviews"]], [(u["cluster"], u.get("settling")) for u in forced["upgrading"]]), ([], [(SEEDED, True)]))
        reviewed, _ = self.collect(FakeFleet(operations=OPERATIONS + [fresh]), now=later + timedelta(minutes=15))
        self.assertEqual([r["cluster"] for r in reviewed["reviews"]], [SEEDED])
        self.assertIn("operation-fresh", [op["name"] for op in reviewed["reviews"][0]["what_happened"]["operations"]])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][SEEDED]["last_run"], "2026-10-15T18:15:00Z")

    def test_a_failed_operation_is_its_own_finding_with_a_guard_re_checked_through_the_listing(self):
        # A failed operation is an incident of its own kind, `Operation/<name>` under
        # `upgrade-operation-failed`, with a failure guard re-checked through the listing every run
        # makes: refreshed while the listing still shows the failure (the held candidate carries the
        # persistence), held with the check unevaluated when the listing fails, cleared with an Info
        # line when a later operation of the same type on the same target reaches DONE without error.
        ops = copy.deepcopy(OPERATIONS)
        errored = next(o for o in ops if o.get("error"))
        bad = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/idle-batch-pool" in o["targetLink"])
        bad["error"], bad["statusMessage"] = errored["error"], errored["statusMessage"]
        name = bad["name"]
        obj = f"Operation/{name}"
        identity = {"check": ur.CHECK_OPERATION_FAILED, "cluster": SEEDED, "namespace": "", "object": obj}
        guard = ur.guard_id(SEEDED, ur.ENTRY_OPERATION, obj)
        first, _ = self.collect(FakeFleet(operations=ops))
        manifest = json.loads(Path(first["manifest_path"]).read_text())
        [filed] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == obj]
        self.assertEqual((filed["check"], filed["severity"], filed["namespace"]), (ur.CHECK_OPERATION_FAILED, ur.MANIFEST_SEVERITY_MAJOR, ""))
        filed_id = self.audit_report.published_id(filed)
        self.assertEqual(filed_id, self.audit_report.published_id(identity))
        [record] = [g for g in first["guards"] if g["id"] == guard]
        self.assertEqual((record["kind"], record["entry"], record["source"], record["check"], record["reviews"], record["reads"], record[ur.OPERATION_GUARD_START_KEY]), (ur.GUARD_KIND_FAILURE, ur.ENTRY_OPERATION, ur.OPERATIONS_READ, ur.CHECK_OPERATION_FAILED, 1, [], "2026-10-08T03:46:22Z"))
        self.assertEqual((record[ur.OPERATION_GUARD_TYPE_KEY], record[ur.OPERATION_GUARD_TARGET_KEY]), ("UPGRADE_NODES", "idle-batch-pool"))
        self.assertTrue(record["evidence"].startswith("UPGRADE_NODES on idle-batch-pool ended DONE: Instance"), record["evidence"])
        self.assertIn(f"### operation DONE — {SEEDED} — `{obj}`", ur.render_report(first))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        # Sunday 2, the listing unchanged: the cluster is unchanged, the guard is refreshed through the
        # listing and its candidate is held under the same id with the persistence.
        second, _ = self.collect(FakeFleet(operations=ops), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(second["operation_guards"], {"refreshed": [guard], "cleared": [], "held": [], "unlisted": []})
        self.assertIn(SEEDED, [u["cluster"] for u in second["unchanged"]])
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        [held] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == obj]
        self.assertEqual((held["check"], held["severity"], held["persistence"], held["entries"]), (ur.CHECK_OPERATION_FAILED, ur.MANIFEST_SEVERITY_MINOR, ["persists since 2026-10-08T18:00:00Z, 2 review(s)"], ur.ENTRY_OPERATION))
        self.assertTrue(held["impact"].startswith(ur.OPERATION_MITIGATE_TEXT))
        self.assertTrue(held["command"].startswith("gcloud container operations list"))
        self.assertEqual(self.audit_report.published_id(held), filed_id)
        self.assertIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        self.assertEqual([(g["reviews"], g["last_seen"]) for g in second["guards"] if g["id"] == guard], [(2, "2026-10-15T18:00:00Z")])
        self.assertIn(ur.OPERATION_GUARDS_SUMMARY_FORMAT.format(refreshed=1, held=0, unlisted=0), ur.render_report(second))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        # A Sunday whose listing failed: the guard is held as it stands, the operation check is
        # unevaluated, no candidate and no stale Warning for it, the run partial.
        third, _ = self.collect(FakeFleet(operations=ops, ops_fail={PROJECT}), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(third["operation_guards"], {"refreshed": [], "cleared": [], "held": [guard], "unlisted": []})
        self.assertEqual([(g["reviews"], g["last_seen"]) for g in third["guards"] if g["id"] == guard], [(2, "2026-10-15T18:00:00Z")])
        manifest = json.loads(Path(third["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertIn({"check": ur.CHECK_OPERATION_FAILED, "reason": "operations read failed"}, seeded["checks_unevaluated"])
        self.assertEqual([c for c in seeded["candidates"] if c["object"] == obj], [])
        self.assertEqual([w for w in third["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD and w["object"] == obj], [])
        self.assertTrue(manifest["partial"])
        self.assertNotIn(filed_id, self.audit_report.still_flagged_ids(manifest, {"findings": []}))
        # Sunday 4, a later operation of the same type on the same target DONE without error: the
        # listing reaches the failed operation through the guard's recorded start, the guard is
        # cleared with an Info line, and no candidate carries the id.
        retry = {**copy.deepcopy(bad), "name": "operation-retry", "startTime": "2026-10-27T03:00:00Z", "endTime": "2026-10-27T03:12:00Z"}
        retry.pop("error", None)
        retry.pop("statusMessage", None)
        fourth, fleet = self.collect(FakeFleet(operations=ops + [retry]), now=datetime(2026, 10, 29, 18, 0, tzinfo=timezone.utc))
        listing = next(c for c in fleet.calls if "operations" in c and "list" in c)
        self.assertIn("2026-10-08T03:46:22Z", " ".join(listing))
        self.assertEqual([(item["id"], item["reason"]) for item in fourth["operation_guards"]["cleared"]], [(guard, ur.OPERATION_GUARD_RETRIED_FORMAT.format(type="UPGRADE_NODES", target="idle-batch-pool", name="operation-retry", end="2026-10-27T03:12:00Z"))])
        self.assertNotIn(guard, {g["id"] for g in fourth["guards"]})
        manifest = json.loads(Path(fourth["manifest_path"]).read_text())
        self.assertEqual([c for e in manifest["clusters"] for c in e.get("candidates") or [] if c["object"] == obj], [])
        self.assertNotIn(filed_id, self.audit_report.collector_flagged_ids(manifest))
        self.assertIn("- " + ur.OPERATION_GUARD_CLEARED_FORMAT.format(id=guard, reason=ur.OPERATION_GUARD_RETRIED_FORMAT.format(type="UPGRADE_NODES", target="idle-batch-pool", name="operation-retry", end="2026-10-27T03:12:00Z")), ur.render_report(fourth))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_a_failed_operation_on_an_unreachable_cluster_is_published_through_the_listing(self):
        # The listing that decides `upgrade-operation-failed` answered although the cluster's credentials
        # did not: the entry is collected with that one check, the five kubectl-backed checks are
        # unevaluated, the credentials error is the limitation, and the Error the report shows is the
        # entry's candidate. With the listing failed too, nothing answered: unreachable, no candidate.
        ops = copy.deepcopy(OPERATIONS)
        errored = next(o for o in ops if o.get("error"))
        bad = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/idle-batch-pool" in o["targetLink"])
        bad["error"], bad["statusMessage"] = errored["error"], errored["statusMessage"]
        obj = f"Operation/{bad['name']}"
        result, _ = self.collect(FakeFleet(operations=ops, broken=["seeded-a"]))
        self.assertIn(obj, [i["object"] for i in result["sections"]["errors"]])
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual((seeded["outcome"], [c["check"] for c in seeded["commands"]]), (ur.MANIFEST_OUTCOME_COLLECTED, [ur.CHECK_OPERATION_FAILED]))
        self.assertEqual([c["check"] for c in seeded["checks_unevaluated"]], [check for check, read in ur.CHECK_READS if read != ur.OPERATIONS_READ])
        self.assertTrue(seeded["limitations"].startswith("reads that failed: get-credentials rc=1"), seeded["limitations"])
        self.assertEqual([(c["check"], c["severity"], c["object"]) for c in seeded["candidates"]], [(ur.CHECK_OPERATION_FAILED, ur.MANIFEST_SEVERITY_MAJOR, obj)])
        self.assertTrue(manifest["partial"])
        document = self.document_from(manifest)
        self.assertIn(SEEDED, [c["name"] for c in document["scope"]["clusters"]])
        self.audit_report.cross_check_manifest(document, manifest)
        self.assertIn(ur.guard_id(SEEDED, ur.ENTRY_OPERATION, obj), {g["id"] for g in result["guards"]})
        unread, _ = self.collect(FakeFleet(operations=ops, broken=["seeded-a"], ops_fail={PROJECT}), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(unread["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual((seeded["outcome"], "candidates" in seeded), (ur.MANIFEST_OUTCOME_UNREACHABLE, False))
        self.assertEqual([i for i in unread["sections"]["errors"] if i["cluster"] == SEEDED], [])

    def test_a_review_whose_pods_read_failed_files_no_candidate_under_an_unevaluated_check(self):
        # With the pods read failed the events read still shows FailedScheduling and BackOff rows: they
        # stay Warnings in the report, but the entry lists the four pod-backed checks as unevaluated and
        # files no candidate under them, fresh or held; the harness files them once the read answers.
        result, _ = self.collect(FakeFleet(kubectl_fail=[("seeded-a", "pods")]))
        warnings = [i for i in result["sections"]["warnings"] if i["cluster"] == SEEDED and i["kind"] == ur.INCIDENT_SYMPTOM]
        self.assertTrue(warnings)
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        unevaluated = {c["check"] for c in seeded["checks_unevaluated"]}
        self.assertEqual(unevaluated, {ur.CHECK_BROKE_WORKLOAD, ur.CHECK_SYMPTOM_TENTATIVE, ur.CHECK_SYMPTOM_UNCLASSIFIED, ur.CHECK_SYMPTOM_PREDATES})
        self.assertEqual([c for c in seeded["candidates"] if c["check"] in unevaluated], [])
        self.assertTrue(all(w["check"] in unevaluated for w in warnings), [w["check"] for w in warnings])
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_an_operation_guard_is_held_when_unlisted_and_cleared_by_a_retry_or_a_gone_pool(self):
        # GKE retains operation records for a limited time: a listing that answered without the
        # guard's operation holds the guard, its candidate standing as it was and an Info line saying
        # so; a later clean operation of the same type on the same target clears it even then, and so
        # does a cluster record that no longer names the target pool.
        ops = copy.deepcopy(OPERATIONS)
        errored = next(o for o in ops if o.get("error"))
        bad = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/idle-batch-pool" in o["targetLink"])
        bad["error"], bad["statusMessage"] = errored["error"], errored["statusMessage"]
        obj = f"Operation/{bad['name']}"
        guard = ur.guard_id(SEEDED, ur.ENTRY_OPERATION, obj)
        self.collect(FakeFleet(operations=ops))
        without = [o for o in ops if o["name"] != bad["name"]]
        unlisted, _ = self.collect(FakeFleet(operations=without), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(unlisted["operation_guards"], {"refreshed": [], "cleared": [], "held": [], "unlisted": [{"id": guard, "reason": ur.OPERATION_GUARD_UNLISTED_FORMAT.format(name=bad["name"])}]})
        self.assertEqual([(g["reviews"], g["last_seen"]) for g in unlisted["guards"] if g["id"] == guard], [(1, "2026-10-15T18:00:00Z")])
        manifest = json.loads(Path(unlisted["manifest_path"]).read_text())
        [held] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == obj]
        self.assertEqual((held["check"], held["severity"], held["persistence"]), (ur.CHECK_OPERATION_FAILED, ur.MANIFEST_SEVERITY_MINOR, ["persists since 2026-10-08T18:00:00Z, 1 review(s)"]))
        report = ur.render_report(unlisted)
        self.assertIn(ur.OPERATION_GUARDS_SUMMARY_FORMAT.format(refreshed=0, held=0, unlisted=1), report)
        self.assertIn("- " + ur.OPERATION_GUARD_HELD_FORMAT.format(id=guard, reason=ur.OPERATION_GUARD_UNLISTED_FORMAT.format(name=bad["name"])), report)
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        retry = {**copy.deepcopy(bad), "name": "operation-retry", "startTime": "2026-10-20T03:00:00Z", "endTime": "2026-10-20T03:12:00Z"}
        retry.pop("error", None)
        retry.pop("statusMessage", None)
        # A clean operation of the same type on another cluster's pool of the same name is no retry
        # of this one: the guard stays held.
        elsewhere = {**retry, "name": "operation-elsewhere", "targetLink": retry["targetLink"].replace("/clusters/seeded-a/", "/clusters/gemma-gpu-upgraded/")}
        self.assertNotEqual(elsewhere["targetLink"], retry["targetLink"])
        other_cluster, _ = self.collect(FakeFleet(operations=without + [elsewhere]), now=datetime(2026, 10, 21, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((other_cluster["operation_guards"]["cleared"], [u["id"] for u in other_cluster["operation_guards"]["unlisted"]]), ([], [guard]))
        self.assertIn(guard, {g["id"] for g in other_cluster["guards"]})
        # A later clean operation of the same type on the same target clears it, the failed one
        # still unlisted.
        cleared, _ = self.collect(FakeFleet(operations=without + [retry]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([(item["id"], item["reason"]) for item in cleared["operation_guards"]["cleared"]], [(guard, ur.OPERATION_GUARD_RETRIED_FORMAT.format(type="UPGRADE_NODES", target="idle-batch-pool", name="operation-retry", end="2026-10-20T03:12:00Z"))])
        self.assertNotIn(guard, {g["id"] for g in cleared["guards"]})
        manifest = json.loads(Path(cleared["manifest_path"]).read_text())
        self.assertEqual([c for e in manifest["clusters"] for c in e.get("candidates") or [] if c["object"] == obj], [])

    def test_an_operation_guard_clears_when_its_target_pool_is_gone(self):
        ops = copy.deepcopy(OPERATIONS)
        errored = next(o for o in ops if o.get("error"))
        bad = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/idle-batch-pool" in o["targetLink"])
        bad["error"], bad["statusMessage"] = errored["error"], errored["statusMessage"]
        obj = f"Operation/{bad['name']}"
        guard = ur.guard_id(SEEDED, ur.ENTRY_OPERATION, obj)
        self.collect(FakeFleet(operations=ops))
        shrunk = cluster_doc("seeded-a")
        shrunk["nodePools"] = [p for p in shrunk["nodePools"] if p["name"] != "idle-batch-pool"]
        gone, _ = self.collect(FakeFleet(clusters=[shrunk, cluster_doc("gemma-gpu-upgraded")], operations=ops), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([(item["id"], item["reason"]) for item in gone["operation_guards"]["cleared"]], [(guard, ur.OPERATION_GUARD_POOL_GONE_FORMAT.format(target="idle-batch-pool"))])
        self.assertNotIn(guard, {g["id"] for g in gone["guards"]})
        manifest = json.loads(Path(gone["manifest_path"]).read_text())
        self.assertEqual([c for e in manifest["clusters"] for c in e.get("candidates") or [] if c["object"] == obj], [])
        self.assertIn("- " + ur.OPERATION_GUARD_CLEARED_FORMAT.format(id=guard, reason=ur.OPERATION_GUARD_POOL_GONE_FORMAT.format(target="idle-batch-pool")), ur.render_report(gone))

    def test_a_regraded_guard_is_held_under_its_latest_check(self):
        # Tuesday's after-upgrade wake files a displaced replica under `upgrade-broke-workload`; Sunday
        # re-grades it (pinned now to a pool no operation in the window touched: medium, a Warning
        # under `upgrade-symptom-tentative`), the guard's check moves and the old id leaves
        # `collector_flagged_ids`; the next Sunday's re-check emits the held candidate under the
        # guard's latest check with Tuesday's first-seen date and three reviews.
        self.collect()
        tuesday_op = copy.deepcopy(next(o for o in ops_for("seeded-a") if "pinned-inference-pool" in o["targetLink"]))
        tuesday_op.update(name="operation-tuesday", startTime="2026-10-13T16:30:00Z", endTime="2026-10-13T17:00:00Z")
        displaced = pod("web-5d8f9c7b6-abcde", namespace="seeded-capacity", scheduled_message="0/4 nodes are available: 1 Insufficient cpu, 3 node(s) didn't match Pod's node affinity/selector.", node_selector={"cloud.google.com/gke-nodepool": "pinned-inference-pool"})
        displaced["metadata"]["creationTimestamp"] = "2026-10-13T16:40:00Z"
        web = "seeded-capacity/Pod/web-5d8f9c7b6-abcde"
        guard = ur.guard_id(SEEDED, 2, web)
        old_identity = {"check": ur.CHECK_BROKE_WORKLOAD, "cluster": SEEDED, "namespace": "seeded-capacity", "object": "Pod/web-5d8f9c7b6-abcde"}
        new_identity = {**old_identity, "check": ur.CHECK_SYMPTOM_TENTATIVE}
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [displaced]}}):
            tuesday, _ = self.collect(FakeFleet(operations=OPERATIONS + [tuesday_op]), now=datetime(2026, 10, 13, 17, 30, tzinfo=timezone.utc), full=False, after_upgrade=True)
        self.assertEqual([(g["check"], g["reviews"], g["first_seen"]) for g in tuesday["guards"] if g["id"] == guard], [(ur.CHECK_BROKE_WORKLOAD, 1, "2026-10-13T17:30:00Z")])
        repinned = copy.deepcopy(displaced)
        repinned["spec"]["nodeSelector"] = {"cloud.google.com/gke-nodepool": "idle-batch-pool"}
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "pods": READS["seeded-a"]["pods"] + [repinned]}}):
            sunday, _ = self.collect(FakeFleet(operations=OPERATIONS + [tuesday_op]), now=datetime(2026, 10, 18, 18, 0, tzinfo=timezone.utc))
            manifest = json.loads(Path(sunday["manifest_path"]).read_text())
            [regraded] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == old_identity["object"]]
            self.assertEqual((regraded["check"], regraded["severity"], regraded["persistence"]), (ur.CHECK_SYMPTOM_TENTATIVE, ur.MANIFEST_SEVERITY_MINOR, ["persists since 2026-10-13T17:30:00Z, 2 review(s)"]))
            self.assertEqual([(g["check"], g["reviews"]) for g in sunday["guards"] if g["id"] == guard], [(ur.CHECK_SYMPTOM_TENTATIVE, 2)])
            flagged = self.audit_report.collector_flagged_ids(manifest)
            self.assertNotIn(self.audit_report.published_id(old_identity), flagged)
            self.assertIn(self.audit_report.published_id(new_identity), flagged)
            self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
            next_sunday, _ = self.collect(FakeFleet(operations=OPERATIONS + [tuesday_op]), now=datetime(2026, 10, 25, 18, 0, tzinfo=timezone.utc))
        self.assertIn(SEEDED, [u["cluster"] for u in next_sunday["unchanged"]])
        manifest = json.loads(Path(next_sunday["manifest_path"]).read_text())
        [held] = [c for c in next(e for e in manifest["clusters"] if e["name"] == SEEDED)["candidates"] if c["object"] == old_identity["object"]]
        self.assertEqual((held["check"], held["severity"], held["persistence"]), (ur.CHECK_SYMPTOM_TENTATIVE, ur.MANIFEST_SEVERITY_MINOR, ["persists since 2026-10-13T17:30:00Z, 3 review(s)"]))
        self.assertEqual(self.audit_report.published_id(held), self.audit_report.published_id(new_identity))
        self.assertNotIn(self.audit_report.published_id(old_identity), self.audit_report.collector_flagged_ids(manifest))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_two_guards_on_one_object_follow_one_check_across_a_regrade(self):
        # Sunday A files inventory-api's entry-3 outage and its unclassified pod symptom as one Error
        # under `upgrade-broke-workload`, two guards on one object. Sunday B reviews the cluster again
        # with the pool operation outside the window: no entry-3 row, the keep rule re-submits that
        # guard, and the pod symptom, recorded now, re-grades the object; every guard of the object
        # takes the new check, so the old identity is resolved once. Sunday C, unchanged, re-checks
        # both and emits one held candidate and one `still_flagged` entry, never a second finding
        # under the identity B resolved.
        workloads = copy.deepcopy(READS["seeded-a"]["workloads"])
        inventory = next(w for w in workloads if w["metadata"]["name"] == "inventory-api")
        inventory["spec"]["replicas"] = 2
        for cond in inventory["status"]["conditions"]:
            if cond["type"] == "Available":
                cond["lastTransitionTime"] = "2026-10-07T04:08:00Z"
        pods = copy.deepcopy(READS["seeded-a"]["pods"])
        next(p for p in pods if p["metadata"]["name"].startswith("inventory-api-"))["spec"]["nodeName"] = "gke-seeded-a-default-pool-62ac8ee0-d595"
        obj = "seeded-stall/Deployment/inventory-api"
        spread, unclassified = ur.guard_id(SEEDED, 3, obj), ur.guard_id(SEEDED, None, obj)
        later = copy.deepcopy(next(o for o in ops_for("seeded-a") if "idle-batch-pool" in o["targetLink"]))
        later.update(name="operation-later", startTime="2026-10-15T16:00:00Z", endTime="2026-10-15T16:05:00Z")
        old_identity = {"check": ur.CHECK_BROKE_WORKLOAD, "cluster": SEEDED, "namespace": "seeded-stall", "object": "Deployment/inventory-api"}
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "workloads": workloads, "pods": pods}}):
            first, _ = self.collect()
            self.assertEqual({g["id"]: g["check"] for g in first["guards"] if g["object"] == obj}, {spread: ur.CHECK_BROKE_WORKLOAD, unclassified: ur.CHECK_BROKE_WORKLOAD})
            second, _ = self.collect(FakeFleet(operations=OPERATIONS + [later]), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
            [review] = [r for r in second["reviews"] if r["cluster"] == SEEDED]
            self.assertEqual([s for s in review["what_failed"] if s["category"] == ur.CATEGORY_UNAVAILABLE], [])
            self.assertIn(obj, review["unavailable_workloads"])
            checks = {g["id"]: g["check"] for g in second["guards"] if g["object"] == obj}
            self.assertEqual(set(checks), {spread, unclassified})
            [moved] = set(checks.values())
            self.assertNotEqual(moved, ur.CHECK_BROKE_WORKLOAD)
            manifest = json.loads(Path(second["manifest_path"]).read_text())
            seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
            self.assertEqual([c["check"] for c in seeded["candidates"] if c["object"] == "Deployment/inventory-api"], [moved])
            self.assertNotIn(self.audit_report.published_id(old_identity), self.audit_report.collector_flagged_ids(manifest))
            self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
            third, _ = self.collect(FakeFleet(operations=OPERATIONS + [later]), now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        self.assertIn(SEEDED, [u["cluster"] for u in third["unchanged"]])
        [recheck] = [r for r in third["rechecks"] if r["cluster"] == SEEDED]
        self.assertTrue({spread, unclassified} <= set(recheck["refreshed"]))
        manifest = json.loads(Path(third["manifest_path"]).read_text())
        seeded = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        [held] = [c for c in seeded["candidates"] if c["object"] == "Deployment/inventory-api"]
        self.assertEqual((held["check"], len(held["persistence"])), (moved, 2))
        [flagged] = [h for h in manifest["still_flagged"] if h["object"] == "Deployment/inventory-api"]
        self.assertEqual((flagged["check"], sorted(flagged["guards"])), (moved, sorted([spread, unclassified])))
        self.assertNotIn(self.audit_report.published_id(old_identity), self.audit_report.collector_flagged_ids(manifest))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        # The belt and braces: were two checks ever to reach the held path, one object is one candidate.
        disagreeing = [{**g, "check": ur.CHECK_BROKE_WORKLOAD if g["id"] == spread else moved, "last_seen": "x"} for g in third["guards"] if g["object"] == obj]
        candidates, flagged = ur._held_candidates(SEEDED, disagreeing, set(), {}, "x")
        self.assertEqual((len(candidates), len(flagged), candidates[0]["object"]), (1, 1, "Deployment/inventory-api"))

    def test_an_unread_declared_project_is_held_and_is_the_manifests_limitation(self):
        # `--scope-unread`: the project is not swept, its known clusters are "Reads that failed"
        # lines and `unreachable` manifest entries the document skips, its entry and guards are held,
        # the fleet record keeps it, and the tool's unread note is the manifest's top-level limitation.
        self.collect(scope_projects=f"{PROJECT},other-project")
        other = "other-project/us-central1-a/elsewhere"
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        ledger["clusters"][other] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        guards = ur.load_json(self.home / ur.GUARDS_FILENAME, {})
        guard = ur.guard_id(other, 7, "apps/Deployment/x")
        guards["guards"].append({**guards["guards"][0], "id": guard, "cluster": other, "entry": 7, "object": "apps/Deployment/x"})
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, guards)
        result, fleet = self.collect(scope_projects=PROJECT, scope_unread="other-project=denied", now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertFalse(any("other-project" in " ".join(c) for c in fleet.calls))
        self.assertEqual((result["fleet"], result["removed_clusters"], result["scope_unread"]), ([PROJECT, "other-project"], [], [("other-project", "denied")]))
        line = ur.UNREAD_PROJECT_TEXT.format(cluster=other, project="other-project", outcome="denied")
        self.assertIn(line, result["failed_reads"])
        self.assertIn(other, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        self.assertIn(guard, {g["id"] for g in result["guards"]})
        self.assertEqual([i for i in result["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD and i["cluster"] == other], [])
        self.assertIn(line, ur.render_report(result).split(ur.INFO_FAILED_READS)[1])
        self.assertIn(ur.INFO_SCOPE_NOTE.format(note=ur.fleet_scope_args.unread_note([("other-project", "denied")])), ur.render_report(result))
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        entry = next(c for c in manifest["clusters"] if c["name"] == other)
        self.assertEqual((entry["outcome"], entry["project"]), (ur.MANIFEST_OUTCOME_UNREACHABLE, "other-project"))
        self.assertIn("declared scope but was not read (denied)", entry["error"])
        self.assertEqual(manifest["limitations"], ur.fleet_scope_args.unread_note([("other-project", "denied")]))
        self.assertIn("other-project (denied)", manifest["limitations"])
        self.assertTrue(manifest["partial"])
        self.assertEqual([c["error"] for c in manifest["clusters"] if c["name"] == ur.UNENUMERATED_PROJECTS_TARGET], [manifest["limitations"]])
        document = self.document_from(manifest)
        self.assertEqual([s["cluster"] for s in document["scope"]["skipped"]], [other, ur.UNENUMERATED_PROJECTS_TARGET])
        self.audit_report.cross_check_manifest(document, manifest)

    def test_a_full_run_handed_the_unresolved_row_prunes_no_project(self):
        # The fleet_scope tool's `declared-scope=unresolved` row names no project (the render answered, or
        # a folder, organisation or selector lookup is unresolved), so the handed set is not the fleet
        # (`sweep_is_declared` is false). A first run with the row still records the project it read, so
        # its reviews write guards. A later full run with the row prunes no project: a ledger project
        # outside the handed set is held with its guards, its known clusters "Reads that failed" lines
        # and `unreachable` manifest entries the document skips, the fleet stays the ledger's set plus
        # the projects read, and the row's note is the manifest's limitation. The next resolved scope
        # prunes against the handed set as before.
        row = f"{ur.fleet_scope_args.UNRESOLVED_SCOPE_ROW}=unresolved"
        first, fleet = self.collect(scope_projects=PROJECT, scope_unread=row)
        self.assertFalse(ur.declared_scope.sweep_is_declared())
        self.assertFalse(any("projects list" in " ".join(c) for c in fleet.calls))
        self.assertEqual((first["fleet"], first["removed_clusters"], first["scope_unread"], first["outside_fleet"], first["held_clusters"], first["scoped"]), ([PROJECT], [], [], [], {}, False))
        self.assertTrue(first["guards"] and all(g["cluster"] in (GEMMA, SEEDED) for g in first["guards"]))
        manifest = json.loads(Path(first["manifest_path"]).read_text())
        self.assertEqual((manifest["limitations"], manifest["partial"], manifest["fleet"]), (ur.fleet_scope_args.UNRESOLVED_SCOPE_NOTE, True, [PROJECT]))
        # No known cluster carries the gap, so the siblings' unenumerated-projects target does: a
        # `gate-failed` entry the document skips, which is what makes `finish` read the run as partial.
        [gap] = [c for c in manifest["clusters"] if c["name"] == ur.UNENUMERATED_PROJECTS_TARGET]
        self.assertEqual((gap["outcome"], gap["error"]), (ur.MANIFEST_OUTCOME_GATE_FAILED, ur.fleet_scope_args.UNRESOLVED_SCOPE_NOTE))
        document = self.document_from(manifest)
        self.assertIn(ur.UNENUMERATED_PROJECTS_TARGET, [s["cluster"] for s in document["scope"]["skipped"]])
        self.assertTrue(self.audit_report.coverage_gaps(document))
        self.audit_report.cross_check_manifest(document, manifest)
        # The reconcile resolves the scope to two projects; the second gains a cluster and a guard.
        self.collect(scope_projects=f"{PROJECT},other-project", now=datetime(2026, 10, 9, 18, 0, tzinfo=timezone.utc))
        other = "other-project/us-central1-a/elsewhere"
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        ledger["clusters"][other] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        guards = ur.load_json(self.home / ur.GUARDS_FILENAME, {})
        guard = ur.guard_id(other, 7, "apps/Deployment/x")
        guards["guards"].append({**guards["guards"][0], "id": guard, "cluster": other, "entry": 7, "object": "apps/Deployment/x"})
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, guards)
        # A Sunday on which the snapshot does not answer: the tool hands the host project and the row.
        held, fleet = self.collect(scope_projects=PROJECT, scope_unread=row, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertFalse(any("other-project" in " ".join(c) for c in fleet.calls))
        line = ur.SCOPE_UNRESOLVED_HOLD_TEXT.format(cluster=other, project="other-project", row=ur.fleet_scope_args.UNRESOLVED_SCOPE_ROW, outcome="unresolved")
        self.assertEqual((held["fleet"], held["removed_clusters"], held["scope_unread"], held["scoped"], held["held_clusters"]), ([PROJECT, "other-project"], [], [], False, {other: line.split(": ", 1)[1]}))
        self.assertIn(line, held["failed_reads"])
        report = ur.render_report(held)
        self.assertIn(line, report.split(ur.INFO_FAILED_READS)[1])
        self.assertNotIn(ur.INFO_REMOVED, report)
        self.assertIn(ur.INFO_SCOPE_NOTE.format(note=ur.fleet_scope_args.UNRESOLVED_SCOPE_NOTE), report)
        self.assertIn(other, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})[ur.LEDGER_PROJECTS_KEY], [PROJECT, "other-project"])
        self.assertIn(guard, {g["id"] for g in held["guards"]})
        self.assertEqual([i for i in held["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD and i["cluster"] == other], [])
        manifest = json.loads(Path(held["manifest_path"]).read_text())
        entry = next(c for c in manifest["clusters"] if c["name"] == other)
        self.assertEqual((entry["outcome"], entry["project"], "candidates" in entry), (ur.MANIFEST_OUTCOME_UNREACHABLE, "other-project", False))
        self.assertIn("declared scope is not resolved yet (declared-scope=unresolved)", entry["error"])
        self.assertEqual((manifest["limitations"], manifest["partial"], manifest["fleet"]), (ur.fleet_scope_args.UNRESOLVED_SCOPE_NOTE, True, [PROJECT, "other-project"]))
        document = self.document_from(manifest)
        self.assertIn(other, [s["cluster"] for s in document["scope"]["skipped"]])
        self.audit_report.cross_check_manifest(document, manifest)
        # The next full run handed the resolved set prunes against it as before.
        narrowed, _ = self.collect(scope_projects=PROJECT, now=datetime(2026, 10, 22, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((narrowed["fleet"], narrowed["removed_clusters"], narrowed["held_clusters"]), ([PROJECT], [other], {}))
        self.assertNotIn(guard, {g["id"] for g in narrowed["guards"]})

    def test_a_full_run_on_an_undeclared_install_holds_what_an_incomplete_listing_omits(self):
        # On an install that declares no scope the listing is the fleet, so a `projects list` that
        # fails, or answers without the active project (filtered), is a set that is not the fleet: a
        # full run sweeps what it has, prunes no project, holds every ledger project outside the
        # listing with its guards, carries the listing's note as the manifest's gap and the report's
        # Scope line, and records the fleet as the ledger's set plus what it read. A complete listing
        # that no longer names a project prunes it, as before.
        both, _ = self.collect(FakeFleet(projects_listed=[PROJECT, "other-project"]), full=True, scope_projects=None, project=None)
        self.assertEqual((both["fleet"], both["scoped"], both.get("scope_note")), ([PROJECT, "other-project"], False, None))
        other = "other-project/us-central1-a/elsewhere"
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        ledger["clusters"][other] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        guards = ur.load_json(self.home / ur.GUARDS_FILENAME, {})
        guard = ur.guard_id(other, 7, "apps/Deployment/x")
        guards["guards"].append({**guards["guards"][0], "id": guard, "cluster": other, "entry": 7, "object": "apps/Deployment/x"})
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, guards)
        failed, _ = self.collect(FakeFleet(projects_list_rc=1), full=True, scope_projects=None, project=None, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertTrue(failed["scope_note"].startswith("gcloud projects list rc=1: PERMISSION_DENIED"), failed["scope_note"])
        self.assertEqual((failed["projects"], failed["fleet"], failed["removed_clusters"], failed["scoped"]), ([PROJECT], [PROJECT, "other-project"], [], False))
        line = ur.LISTING_INCOMPLETE_HOLD_TEXT.format(cluster=other, project="other-project")
        self.assertEqual(failed["held_clusters"], {other: line.split(": ", 1)[1]})
        self.assertIn(line, failed["failed_reads"])
        self.assertIn(guard, {g["id"] for g in failed["guards"]})
        self.assertIn(other, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})[ur.LEDGER_PROJECTS_KEY], [PROJECT, "other-project"])
        self.assertEqual([i for i in failed["sections"]["warnings"] if i["kind"] == ur.INCIDENT_STALE_GUARD and i["cluster"] == other], [])
        report = ur.render_report(failed)
        self.assertIn(ur.INFO_SCOPE_NOTE.format(note=failed["scope_note"]), report)
        self.assertNotIn(ur.INFO_REMOVED, report)
        manifest = json.loads(Path(failed["manifest_path"]).read_text())
        self.assertEqual((manifest["partial"], manifest["limitations"], manifest["fleet"]), (True, failed["scope_note"], [PROJECT, "other-project"]))
        entry = next(c for c in manifest["clusters"] if c["name"] == other)
        self.assertEqual((entry["outcome"], entry["error"]), (ur.MANIFEST_OUTCOME_UNREACHABLE, line.split(": ", 1)[1]))
        [gap] = [c for c in manifest["clusters"] if c["name"] == ur.UNENUMERATED_PROJECTS_TARGET]
        self.assertEqual((gap["outcome"], gap["error"]), (ur.MANIFEST_OUTCOME_GATE_FAILED, failed["scope_note"]))
        document = self.document_from(manifest)
        self.assertEqual([s["cluster"] for s in document["scope"]["skipped"]], [other, ur.UNENUMERATED_PROJECTS_TARGET])
        self.audit_report.cross_check_manifest(document, manifest)
        # A listing that answers without the active project is filtered: the same hold, the third
        # project it did name swept and joined.
        filtered, _ = self.collect(FakeFleet(projects_listed=["third-project"]), full=True, scope_projects=None, project=None, now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(filtered["scope_note"], ur.LISTING_FILTERED_NOTE_FORMAT.format(project=PROJECT, count=1))
        self.assertEqual((filtered["projects"], filtered["fleet"], filtered["removed_clusters"], list(filtered["held_clusters"])), ([PROJECT, "third-project"], [PROJECT, "other-project", "third-project"], [], [other]))
        # No active gcloud project: the listing cannot be checked against one, so it holds whatever it
        # names; an empty one is the failed case, and nothing is swept or pruned.
        unchecked, _ = self.collect(FakeFleet(projects_listed=["third-project"], active_project=""), full=True, scope_projects=None, project=None, now=datetime(2026, 10, 16, 19, 0, tzinfo=timezone.utc))
        self.assertEqual((unchecked["scope_note"], unchecked["projects"], unchecked["removed_clusters"], sorted(unchecked["held_clusters"])), (ur.LISTING_UNCHECKED_NOTE_FORMAT.format(count=1), ["third-project"], [], sorted([GEMMA, SEEDED, other])))
        self.assertIn(guard, {g["id"] for g in unchecked["guards"]})
        empty, _ = self.collect(FakeFleet(projects_listed=[], active_project=""), full=True, scope_projects=None, project=None, now=datetime(2026, 10, 16, 20, 0, tzinfo=timezone.utc))
        self.assertEqual((empty["scope_note"], empty["projects"], empty["fleet"], empty["removed_clusters"], sorted(empty["held_clusters"])), (ur.LISTING_EMPTY_NOTE_TEXT, [], [PROJECT, "other-project", "third-project"], [], sorted([GEMMA, SEEDED, other])))
        self.assertIn(guard, {g["id"] for g in empty["guards"]})
        self.assertEqual(sorted(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"]), sorted([GEMMA, SEEDED, other]))
        self.assertTrue(any(line.startswith("project discovery named no project") for line in empty["failed_reads"]), empty["failed_reads"])
        manifest = json.loads(Path(empty["manifest_path"]).read_text())
        self.assertEqual((manifest["partial"], manifest["limitations"], [c["name"] for c in manifest["clusters"] if c["outcome"] == ur.MANIFEST_OUTCOME_GATE_FAILED]), (True, ur.LISTING_EMPTY_NOTE_TEXT, [ur.UNENUMERATED_PROJECTS_TARGET]))
        # A complete listing that no longer names the project prunes it, as before.
        complete, _ = self.collect(FakeFleet(projects_listed=[PROJECT]), full=True, scope_projects=None, project=None, now=datetime(2026, 10, 17, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((complete.get("scope_note"), complete["fleet"], complete["removed_clusters"]), (None, [PROJECT], [other]))
        self.assertNotIn(guard, {g["id"] for g in complete["guards"]})

    def test_a_review_that_raises_keeps_the_listing_backed_operation_check_and_guard(self):
        # `_safe_review`'s fallback keeps what the listing established before any read, as `review_cluster`
        # records it first: a failed operation on a cluster whose review raised is `collected` on the
        # operation check with the five kubectl checks unevaluated, its Error the entry's `major`
        # candidate, the operation guard written, and the raise the limitation, as the credentials path
        # already is. With the listing failed too, nothing backs the check: gate-failed, no candidate.
        ops = copy.deepcopy(OPERATIONS)
        errored = next(o for o in ops if o.get("error"))
        bad = next(o for o in ops if o["operationType"] == "UPGRADE_NODES" and "/clusters/seeded-a/nodePools/idle-batch-pool" in o["targetLink"])
        bad["error"], bad["statusMessage"] = errored["error"], errored["statusMessage"]
        obj = f"Operation/{bad['name']}"
        guard = ur.guard_id(SEEDED, ur.ENTRY_OPERATION, obj)

        def boom(*args, **kwargs):
            raise RuntimeError("planted")

        with mock.patch.object(ur, "collect_symptoms", boom):
            result, _ = self.collect(FakeFleet(operations=ops))
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual((seeded["reviewed"], seeded["partial"], seeded["answered"], [c["check"] for c in seeded["commands"]]), (False, list(ur.CORE_READS), [], [ur.CHECK_OPERATION_FAILED]))
        self.assertEqual([g["id"] for g in seeded["guards"]], [guard])
        self.assertTrue(any(e.startswith("review failed: RuntimeError('planted')") for e in seeded["read_errors"]))
        [incident] = [i for i in result["sections"]["errors"] if i["object"] == obj]
        self.assertEqual((incident["kind"], [g["id"] for g in incident["guards"]]), (ur.INCIDENT_OPERATION, [guard]))
        report = ur.render_report(result)
        self.assertNotIn(ur.OPERATION_NO_GUARD_TEXT, report)
        self.assertIn(f"guard `{guard}` first seen", report)
        self.assertIn(f"- {SEEDED}: review failed:", report)
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        entry = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual((entry["outcome"], [c["check"] for c in entry["commands"]]), (ur.MANIFEST_OUTCOME_COLLECTED, [ur.CHECK_OPERATION_FAILED]))
        self.assertEqual([c["check"] for c in entry["checks_unevaluated"]], [check for check, read in ur.CHECK_READS if read != ur.OPERATIONS_READ])
        self.assertEqual([(c["check"], c["severity"], c["object"]) for c in entry["candidates"]], [(ur.CHECK_OPERATION_FAILED, ur.MANIFEST_SEVERITY_MAJOR, obj)])
        self.assertTrue(entry["limitations"].startswith("reads that failed: review failed: RuntimeError('planted')"), entry["limitations"])
        self.assertTrue(manifest["partial"])
        self.assertIn(guard, {g["id"] for g in result["guards"]})
        document = self.document_from(manifest)
        self.assertIn(SEEDED, [c["name"] for c in document["scope"]["clusters"]])
        self.audit_report.cross_check_manifest(document, manifest)
        with mock.patch.object(ur, "collect_symptoms", boom):
            unread, _ = self.collect(FakeFleet(operations=ops, ops_fail={PROJECT}), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        manifest = json.loads(Path(unread["manifest_path"]).read_text())
        entry = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual((entry["outcome"], "candidates" in entry), (ur.MANIFEST_OUTCOME_GATE_FAILED, False))
        self.assertEqual([i for i in unread["sections"]["errors"] if i["cluster"] == SEEDED], [])

    def test_three_guards_on_one_object_are_one_candidate(self):
        # Two event-only guards on inference-server (a volume attach, a webhook rejection) beside its
        # pod-sourced entry-2 guard. The next run re-observes the pod guard, and the event guards
        # through the object still failing: no stale Warning, one candidate, one identity.
        events = READS["seeded-a"]["events"] + [
            event("FailedAttachVolume", "AttachVolume.Attach failed for volume pv-1", name="inference-server-778b78fdb8-zzzzz", namespace="seeded-capacity"),
            event("FailedCreate", 'failed calling webhook "gate.example.io"', kind="ReplicaSet", name="inference-server-778b78fdb8", namespace="seeded-capacity"),
        ]
        with mock.patch.dict(READS, {"seeded-a": {**READS["seeded-a"], "events": events}}):
            first, _ = self.collect()
        self.assertEqual({g["entry"] for g in first["guards"] if g["object"] == INFERENCE and g["kind"] == ur.GUARD_KIND_FAILURE}, {2, 7, 19})
        second, _ = self.collect(now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([w for w in second["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD], [])
        [recheck] = [r for r in second["rechecks"] if r["cluster"] == SEEDED]
        self.assertTrue({ur.guard_id(SEEDED, e, INFERENCE) for e in (2, 7, 19)} <= set(recheck["refreshed"]))
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        seeded = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        # All three guards were filed with the object's Error (`upgrade-broke-workload`): one
        # candidate under that check, the re-observed pod guard and the two held event guards in it.
        [candidate] = [c for c in seeded["candidates"] if c["object"] == "Deployment/inference-server"]
        self.assertEqual((candidate["check"], candidate["namespace"], candidate["entries"], candidate["severity"]), (ur.CHECK_BROKE_WORKLOAD, "seeded-capacity", "2, 7, 19", ur.MANIFEST_SEVERITY_MINOR))
        self.assertEqual(candidate["persistence"], ["persists since 2026-10-08T18:00:00Z, 2 review(s)"] * 3)
        self.assertNotIn("not_recheckable", candidate)
        [held] = [h for h in manifest["still_flagged"] if h["object"] == "Deployment/inference-server"]
        self.assertEqual((held["check"], held["guards"]), (ur.CHECK_BROKE_WORKLOAD, [ur.guard_id(SEEDED, 2, INFERENCE), ur.guard_id(SEEDED, 7, INFERENCE), ur.guard_id(SEEDED, 19, INFERENCE)]))
        document = self.document_from(manifest)
        ids = [self.audit_report.derive_finding_id(f) for f in document["findings"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.audit_report.cross_check_manifest(document, manifest)

    def test_an_api_refusal_naming_another_project_is_a_failed_read_not_an_empty_project(self):
        # With a quota project whose Kubernetes Engine API is off, every `--project X` call fails with
        # a refusal naming the quota project; read as X's own, every project listed empty and a full
        # run pruned the fleet. The refusal is "no cluster here" only when it names this project
        # (`collect.refusal_owner`, the rule fleet_waste and fleet_stockout carry); otherwise it is a
        # failed read, held, for both listings.
        self.collect()
        quota, _ = self.collect(FakeFleet(api_off=[PROJECT], api_off_names="quota-proj"), now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((quota["removed_clusters"], quota["projects"], quota["fleet"], quota["operations_unread"]), ([], [PROJECT], [PROJECT], [PROJECT]))
        self.assertTrue(any(line.startswith(f"{PROJECT}: clusters list refused and the refusal names another project ('quota-proj')") for line in quota["failed_reads"]), quota["failed_reads"])
        self.assertTrue(any(line.startswith(f"{PROJECT}: operations list refused and the refusal names another project ('quota-proj')") for line in quota["failed_reads"]), quota["failed_reads"])
        self.assertTrue({GEMMA, SEEDED} <= {g["cluster"] for g in quota["guards"]})
        self.assertEqual(sorted(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"]), [GEMMA, SEEDED])
        manifest = json.loads(Path(quota["manifest_path"]).read_text())
        self.assertEqual({c["name"]: c["outcome"] for c in manifest["clusters"]}, {GEMMA: ur.MANIFEST_OUTCOME_GATE_FAILED, SEEDED: ur.MANIFEST_OUTCOME_GATE_FAILED})
        self.assertTrue(manifest["partial"])
        self.assertNotIn(ur.INFO_REMOVED, ur.render_report(quota))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        # A refusal naming this project is the empty project it always was: its clusters leave.
        own, _ = self.collect(FakeFleet(api_off=[PROJECT]), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((own["removed_clusters"], own["failed_reads"]), ([GEMMA, SEEDED], []))

    def test_the_read_budget_ends_the_reads_and_holds_the_rest_for_the_next_run(self):
        # The run's own deadline under the SOP's 600 s, checked as each review and re-check starts:
        # past it no further cluster is read. What was read is written; a cluster not reached is held
        # (ledger and guards untouched, `gate-failed` with the budget reason, no stale Warning) and,
        # since reviews run in last-reviewed order, read first next run; a re-check the deadline defers
        # holds its guards with their checks unevaluated. With the budget never spent nothing changes.
        # The budget is spent the moment the first review's last read answers: every subprocess
        # consults the clock, so the flag flips on the fleet's side rather than by counting calls.
        state = {"spent": False}
        fleet = FakeFleet()

        def run(argv, **kwargs):
            result = fleet(argv, **kwargs)
            if argv[0] == "kubectl" and argv[2] == ur.KUBECTL_READS[-1][1]:
                state["spent"] = True
            return result

        def clock():
            return float(ur.RUN_DEADLINE_S) if state["spent"] else 0.0

        manifest_file = str(self.home / "manifest.json")
        with redirect_stderr(io.StringIO()):
            first = ur.collect(args(manifest_file=manifest_file), run=run, now=NOW, max_workers=1, clock=clock)
        self.assertEqual(([r["cluster"] for r in first["reviews"]], first["deferred"], first["budget_spent"], first["deferred_rechecks"]), ([GEMMA], [SEEDED], True, 0))
        self.assertEqual(sorted(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"]), [GEMMA])
        self.assertEqual({g["cluster"] for g in first["guards"]}, {GEMMA})
        self.assertIn(ur.BUDGET_SPENT_TEXT.format(cluster=SEEDED, seconds=ur.RUN_DEADLINE_S, count=1), first["failed_reads"])
        self.assertEqual([w for w in first["sections"]["warnings"] if w["kind"] == ur.INCIDENT_STALE_GUARD], [])
        report = ur.render_report(first)
        self.assertIn(ur.INFO_BUDGET_SPENT.format(seconds=ur.RUN_DEADLINE_S, reviewed=1, rechecked=0, cut=0, cut_rechecks=0, deferred=1, deferred_rechecks=0), report)
        manifest = json.loads(Path(first["manifest_path"]).read_text())
        entry = next(c for c in manifest["clusters"] if c["name"] == SEEDED)
        self.assertEqual((entry["outcome"], entry["error"], manifest["partial"]), (ur.MANIFEST_OUTCOME_GATE_FAILED, ur.BUDGET_SPENT_REASON.format(seconds=ur.RUN_DEADLINE_S), True))
        document = self.document_from(manifest)
        self.assertIn(SEEDED, [s["cluster"] for s in document["scope"]["skipped"]])
        self.audit_report.cross_check_manifest(document, manifest)
        # The next run reads the held cluster first (never reviewed sorts before GEMMA's last run) and
        # defers GEMMA's re-check: its guards held, their checks unevaluated, the reason on the report.
        state["spent"] = False
        with redirect_stderr(io.StringIO()):
            second = ur.collect(args(manifest_file=manifest_file), run=run, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), max_workers=1, clock=clock)
        self.assertEqual(([r["cluster"] for r in second["reviews"]], second["deferred"], second["deferred_rechecks"]), ([SEEDED], [], 1))
        self.assertEqual(sorted(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"]), [GEMMA, SEEDED])
        self.assertTrue({GEMMA, SEEDED} <= {g["cluster"] for g in second["guards"]})
        manifest = json.loads(Path(second["manifest_path"]).read_text())
        gemma = next(c for c in manifest["clusters"] if c["name"] == GEMMA)
        self.assertEqual(gemma["outcome"], ur.MANIFEST_OUTCOME_COLLECTED)
        self.assertTrue(gemma.get("checks_unevaluated"))
        self.assertIn(ur.RECHECK_DEFERRED_TEXT.format(seconds=ur.RUN_DEADLINE_S), gemma["limitations"])
        report = ur.render_report(second)
        self.assertIn(ur.STALE_UNREAD_TEXT.format(errors=ur.RECHECK_DEFERRED_TEXT.format(seconds=ur.RUN_DEADLINE_S)), report)
        held = len([g for g in first["guards"] if g["cluster"] == GEMMA and g.get("entry") != ur.ENTRY_OPERATION])
        self.assertIn(ur.RECHECK_DEFERRED_LINE.format(guards=held), report)
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        with redirect_stderr(io.StringIO()):
            third = ur.collect(args(manifest_file=manifest_file), run=FakeFleet(), now=datetime(2026, 10, 16, 18, 0, tzinfo=timezone.utc), max_workers=1)
        self.assertEqual((third["deferred"], third["deferred_rechecks"], third["budget_spent"]), ([], 0, False))
        self.assertNotIn("Read budget spent", ur.render_report(third))

    def test_a_stalled_read_is_cut_at_the_time_left_and_the_run_ends_under_the_limit(self):
        # Every subprocess gets the smaller of its own timeout and the time left under the deadline,
        # and one attempted past it fails at once with the budget as its error: a cluster whose API
        # server hangs costs the run the time left, never a timeout per read, so the run ends under
        # the terminal's limit with the manifest written. The cut cluster is a partial review (here
        # nothing answered: the credentials-failed shape, `collected` on the operation check alone,
        # `partial_read` recorded); the next cluster is held for the next run.
        # The run reads the fake's clock, which the stall advances by the time the read was given
        # rather than sleeping: the cut is asserted on that clock, not on a second of wall time.
        fleet = FakeFleet(stall={("gemma-gpu-upgraded", "pods"): 30.0})
        manifest_file = str(self.home / "manifest.json")
        with mock.patch.object(ur, "RUN_DEADLINE_S", 1), redirect_stderr(io.StringIO()):
            result = ur.collect(args(manifest_file=manifest_file), run=fleet, now=NOW, max_workers=1, clock=fleet.clock)
        [(_, _, given)] = fleet.timeouts
        self.assertEqual((given, fleet.now), (1.0, 1.0))
        self.assertEqual(len([c for c in fleet.calls if c[0] == "kubectl"]), 1)
        gemma = next(r for r in result["reviews"] if r["cluster"] == GEMMA)
        self.assertEqual((gemma["reviewed"], gemma["answered"], gemma["partial"]), (False, [], list(ur.CORE_READS)))
        # The read the deadline fell inside carries the budget as its error, the hang's own text after
        # it, so the operator reads a spent budget rather than a hung API server.
        self.assertTrue(any(e.startswith("pods: kubectl get --raw '/api/v1/pods?limit=500' rc=124: " + ur.BUDGET_CUT_TEXT.format(seconds=1, given=1) + "; timed out") for e in gemma["read_errors"]), gemma["read_errors"])
        self.assertTrue(any(e.startswith("nodes: kubectl get --raw '/api/v1/nodes?limit=100' rc=124: " + ur.BUDGET_READ_TEXT.format(seconds=1)) for e in gemma["read_errors"]), gemma["read_errors"])
        self.assertEqual((result["deferred"], result["budget_spent"]), ([SEEDED], True))
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        entry = next(c for c in manifest["clusters"] if c["name"] == GEMMA)
        self.assertEqual((entry["outcome"], [c["check"] for c in entry["commands"]], len(entry["checks_unevaluated"])), (ur.MANIFEST_OUTCOME_COLLECTED, [ur.CHECK_OPERATION_FAILED], 5))
        self.assertIn(ur.BUDGET_READ_TEXT.format(seconds=1), entry["limitations"])
        self.assertEqual(next(c for c in manifest["clusters"] if c["name"] == SEEDED)["outcome"], ur.MANIFEST_OUTCOME_GATE_FAILED)
        self.assertTrue(manifest["partial"])
        self.assertEqual(ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"][GEMMA]["partial_read"], "2026-10-08T18:00:00Z")
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_the_cluster_reads_are_paged_raw_reads_with_the_events_selector(self):
        """The real paging, not the adapter: every read in KUBECTL_READS is one
        `kubectl get --raw` collection read per kind, the Warning-events field
        selector rides on the events pages, a pods continue token is followed,
        and a page the shim cut (exit 74) fails that read alone, named by rc."""
        issued = []

        def run(argv, *, timeout=None, env=None):
            # Each page's Run carries the argv that ran, as `default_run`'s does: the
            # error names the failing page from it.
            issued.append(argv)
            path, _, query = argv[3].partition("?")
            if path == "/api/v1/pods" and "continue=" not in query:
                return ur.Run(argv, 0, json.dumps({"metadata": {"continue": "more"}, "items": [{"metadata": {"name": "a", "namespace": "ns", "managedFields": [{}]}}]}), "", 0.01)
            if path == "/apis/apps/v1/replicasets":
                return ur.Run(argv, 74, '{"items": [{"metadata": {"na', "credential proxy output truncated at 8388608 bytes (kept 8388608 bytes of stdout; exit 74)", 0.01)
            return ur.Run(argv, 0, json.dumps({"metadata": {}, "items": []}), "", 0.01)

        with mock.patch.object(ur, "paged_dump", _shared_run_tests.cr.paged_dump):
            reads, errors = ur.read_cluster(Path(self.tmp.name) / "kc.yaml", run=run)
        paths = [a[3] for a in issued]
        self.assertTrue(all(a[:3] == ["kubectl", "get", "--raw"] for a in issued))
        self.assertIn("/api/v1/events?limit=500&fieldSelector=type%3DWarning", paths)
        self.assertIn("/api/v1/pods?limit=500&continue=more", paths)
        self.assertIn("/api/v1/nodes?limit=100", paths)
        self.assertEqual(["a"], [p["metadata"]["name"] for p in reads["pods"]])
        self.assertNotIn("managedFields", reads["pods"][0]["metadata"])
        self.assertEqual([], reads["owners"])
        self.assertEqual(1, len(errors))
        # The error names the replicasets page, not the read's kind list, which would not say
        # which of the two kinds' pages failed.
        self.assertTrue(errors[0].startswith("owners: kubectl get --raw '/apis/apps/v1/replicasets?limit=500' rc=74: credential proxy output truncated"), errors[0])
        self.assertNotIn("replicasets,jobs", errors[0])
        # The jobs page is never asked once the replicasets page failed.
        self.assertNotIn("/apis/batch/v1/jobs?limit=500", paths)

    def test_a_cut_last_read_counts_the_review_and_the_recheck_as_cut(self):
        # When the deadline falls inside the last read a review or a re-check makes, no later read is
        # refused outright; the cut read itself carries the budget's prefix, so the review (and on the
        # next run the re-check) is counted as cut mid-read and its limitation names the budget.
        last = ur.KUBECTL_READS[-1][0]
        fleet = FakeFleet(clusters=[cluster_doc("gemma-gpu-upgraded")], stall={("gemma-gpu-upgraded", last): 30.0})
        with mock.patch.object(ur, "RUN_DEADLINE_S", 1), redirect_stderr(io.StringIO()):
            result = ur.collect(args(manifest_file=str(self.home / "manifest.json")), run=fleet, now=NOW, max_workers=1, clock=fleet.clock)
        [review] = result["reviews"]
        # The last read is an Info-only one (endpoint slices), so the review stays complete on its core
        # reads; the cut is still counted and named under "Reads that failed".
        self.assertEqual((result["budget_spent"], result["budget"]["cut"], result["budget"]["cut_rechecks"], review["partial"]), (True, 1, 0, []))
        last_page = ur.failed_page_text(ur.collector_run.list_argv(ur.KUBECTL_READS[-1][1]))
        self.assertEqual([e for e in review["read_errors"] if ur.BUDGET_PREFIX_FORMAT.format(seconds=1) in e], [f"{last}: {last_page} rc=124: " + ur.BUDGET_CUT_TEXT.format(seconds=1, given=1) + "; timed out"])
        self.assertTrue(any(ur.BUDGET_CUT_TEXT.format(seconds=1, given=1) in line for line in result["failed_reads"]), result["failed_reads"])
        # The next run re-checks the cluster for its guards; the re-check's one read cut the same way
        # counts as a re-check cut mid-read, not as a hung read.
        fleet = FakeFleet(clusters=[cluster_doc("gemma-gpu-upgraded")], stall={("gemma-gpu-upgraded", "pods"): 30.0})
        with mock.patch.object(ur, "RUN_DEADLINE_S", 1), redirect_stderr(io.StringIO()):
            second = ur.collect(args(manifest_file=str(self.home / "manifest.json")), run=fleet, now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc), max_workers=1, clock=fleet.clock)
        [recheck] = second["rechecks"]
        self.assertEqual((second["budget_spent"], second["budget"]["cut"], second["budget"]["cut_rechecks"], recheck.get("deferred", False)), (True, 0, 1, False))
        self.assertTrue(any(ur.BUDGET_CUT_TEXT.format(seconds=1, given=1) in e for e in recheck["errors"]), recheck["errors"])
        self.assertIn(ur.INFO_BUDGET_SPENT.format(seconds=1, reviewed=0, rechecked=1, cut=0, cut_rechecks=1, deferred=0, deferred_rechecks=0), ur.render_report(second))

    def test_a_budget_spent_inside_the_last_review_is_said_on_the_report(self):
        # With nothing queued behind it, a read cut inside the last review deferred nothing, yet the
        # budget was spent: the flag comes from the cut reads and the clock, the budget dict counts
        # the cut review, and the Info line is printed.
        fleet = FakeFleet(clusters=[cluster_doc("gemma-gpu-upgraded")], stall={("gemma-gpu-upgraded", "pods"): 30.0})
        with mock.patch.object(ur, "RUN_DEADLINE_S", 1), redirect_stderr(io.StringIO()):
            result = ur.collect(args(manifest_file=str(self.home / "manifest.json")), run=fleet, now=NOW, max_workers=1, clock=fleet.clock)
        self.assertEqual((result["deferred"], result["deferred_rechecks"], result["budget_spent"], result["budget"]["cut"], result["budget"]["cut_rechecks"]), ([], 0, True, 1, 0))
        self.assertIn(ur.INFO_BUDGET_SPENT.format(seconds=1, reviewed=1, rechecked=0, cut=1, cut_rechecks=0, deferred=0, deferred_rechecks=0), ur.render_report(result))
        self.assertTrue(json.loads(Path(result["manifest_path"]).read_text())["partial"])

    def test_api_disabled_project_does_not_make_the_run_partial(self):
        # A project whose Kubernetes Engine API is off is an empty project, not a failed read, as the
        # sibling collectors count it: no gap, the run complete, and on a full run its ledger clusters
        # (from before the API was turned off) leave like any cluster a successful listing no longer names.
        result, _ = self.collect(FakeFleet(api_off=["no-gke-project"]), scope_projects=f"{PROJECT},no-gke-project")
        manifest = json.loads(Path(result["manifest_path"]).read_text())
        self.assertFalse(manifest["partial"])
        self.assertEqual([c["name"] for c in manifest["clusters"]], [GEMMA, SEEDED])
        self.assertEqual(manifest["fleet"], [PROJECT, "no-gke-project"])
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)
        old = "no-gke-project/us-central1-a/retired"
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        ledger["clusters"][old] = {"control_plane": "1.0.0", "node_pools": {}, "channel": "", "first_seen": "2026-10-01T00:00:00Z", "last_run": "2026-10-01T00:00:00Z"}
        ur.write_json_atomically(self.home / ur.LEDGER_FILENAME, ledger)
        guards = ur.load_json(self.home / ur.GUARDS_FILENAME, {})
        guard = ur.guard_id(old, 7, "apps/Deployment/x")
        guards["guards"].append({**guards["guards"][0], "id": guard, "cluster": old, "entry": 7, "object": "apps/Deployment/x"})
        ur.write_json_atomically(self.home / ur.GUARDS_FILENAME, guards)
        later, _ = self.collect(FakeFleet(api_off=["no-gke-project"]), scope_projects=f"{PROJECT},no-gke-project", now=datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual((later["removed_clusters"], later["failed_reads"], later["fleet"]), ([old], [], [PROJECT, "no-gke-project"]))
        self.assertNotIn(old, ur.load_json(self.home / ur.LEDGER_FILENAME, {})["clusters"])
        self.assertNotIn(guard, {g["id"] for g in later["guards"]})
        self.assertIn(f"- {old}: no longer listed by its project", ur.render_report(later))
        manifest = json.loads(Path(later["manifest_path"]).read_text())
        self.assertEqual((manifest["partial"], "limitations" in manifest, old in [c["name"] for c in manifest["clusters"]]), (False, False, False))
        self.audit_report.cross_check_manifest(self.document_from(manifest), manifest)

    def test_dry_run_and_no_flag_write_no_manifest(self):
        result, _ = self.collect(manifest_file=None)
        self.assertNotIn("manifest_path", result)
        result, _ = self.collect(dry_run=True)
        self.assertNotIn("manifest_path", result)
        self.assertFalse((self.home / "manifest.json").exists())

    def test_no_check_is_on_the_major_sweep(self):
        self.assertFalse({check for check, _ in ur.CHECK_READS} & self.audit_report.MAJOR_SWEEP_CHECKS)
        self.assertEqual(ur.AUDIT_ID, "upgrade-retrospective")


SOP_PATH = Path(__file__).resolve().parents[3] / "governance" / "upgrade_retrospective_sop.md"
ORCHESTRATION_SOP_PATH = Path(__file__).resolve().parents[3] / "governance" / "upgrade_rollout_orchestration_sop.md"
LATER = NOW + timedelta(days=8)  # past every fixture operation's after-week
KONNECTIVITY = ("kube-system", "konnectivity-agent")
WINDOW = (datetime(2026, 10, 6, 3, 27, tzinfo=timezone.utc), datetime(2026, 10, 6, 3, 35, tzinfo=timezone.utc))


def symptom(obj, entry=1, confidence=None, system=False, predates=False, recreated=False, category=None):
    return {"object": obj, "category": category or ur.CATEGORY_NOT_READY, "system": system, "predates_upgrade": predates, "recreated_only": recreated, "reason": "x", "classifications": [{"entry": entry, "confidence": confidence or ur.HIGH, "title": "t", "evidence": "e"}]}


def review_for(symptoms=(), operations=None, partial=()):
    """The parts of a review the gate reads."""
    ops = operations if operations is not None else [{"name": "op-1", "type": "UPGRADE_MASTER", "target": "control plane", "start": "2026-10-06T03:27:00Z", "end": "2026-10-06T03:35:00Z", "duration_s": 480, "status": "DONE", "error": None}]
    return {"cluster": SEEDED, "project": PROJECT, "location": LOCATION, "name": "seeded-a", "what_happened": {"status": ur.STATUS_UPGRADED, "operations": ops}, "what_failed": list(symptoms), "partial": list(partial), "read_errors": []}


class LogVolumeTest(unittest.TestCase):
    def test_the_two_weeks_are_anchored_on_the_window(self):
        session = FakeSession()
        volume = ur.fetch_log_volume(session, PROJECT, "seeded-a", LOCATION, *WINDOW, now=LATER)
        self.assertIsNone(volume["error"])
        (_, before, _), (_, after, _) = session.calls
        self.assertEqual((before["interval.startTime"], before["interval.endTime"]), ("2026-09-29T03:27:00Z", "2026-10-06T03:27:00Z"))
        self.assertEqual((after["interval.startTime"], after["interval.endTime"]), ("2026-10-06T03:35:00Z", "2026-10-13T03:35:00Z"))
        self.assertEqual(before["aggregation.alignmentPeriod"], "604800s")
        self.assertEqual(before["aggregation.groupByFields"], [
            "resource.labels.namespace_name", "resource.labels.container_name",
            "resource.labels.project_id", "resource.labels.location", "resource.labels.cluster_name",
        ])
        self.assertIn('resource.labels.cluster_name="seeded-a"', before["filter"])
        self.assertTrue(volume["after_complete"])
        self.assertGreater(volume["before_total"], 0)
        self.assertGreater(volume["after_total"], 0)

    def test_the_log_volume_read_is_one_the_broker_admits_while_a_cluster_is_excluded(self):
        # monitoring_exclusion holds a profile task's timeSeries read to an
        # anchored filter and a reducer grouped by the three cluster labels.
        import urllib.parse

        import monitoring_exclusion
        session = FakeSession()
        ur.fetch_log_volume(session, PROJECT, "seeded-a", LOCATION, *WINDOW, now=LATER)
        for _, params, _ in session.calls:
            with self.subTest(start=params["interval.startTime"]):
                query = urllib.parse.urlencode(params, doseq=True)
                monitoring_exclusion.rebuilt_query(query, PROJECT, LOCATION, "seeded-a")

    def test_the_printed_log_volume_is_unchanged_by_the_cluster_group_by(self):
        # Grouping by the three cluster labels adds them to each series of a
        # one-cluster read and splits nothing: the rows the gate prints, and
        # the totals, are byte-identical. Only the request parameters change.
        class Labelled(FakeSession):
            def get(self, url, params=None, timeout=None):
                answer = super().get(url, params, timeout)
                body = json.loads(answer.text)
                for series in body["timeSeries"]:
                    series["resource"]["labels"].update(project_id=PROJECT, location=LOCATION, cluster_name="seeded-a")
                return FakeResponse(200, json.dumps(body))

        printed = []
        for session in (FakeSession(scale={("kube-system", "fluentbit-gke"): 5}),
                        Labelled(scale={("kube-system", "fluentbit-gke"): 5})):
            volume = ur.fetch_log_volume(session, PROJECT, "seeded-a", LOCATION, *WINDOW, now=LATER)
            gate = {"verdict": ur.GATE_RISK, "reasons": ["r"], "first_start": volume["first_start"],
                    "last_end": volume["last_end"], "after_complete_at": volume["after_end"],
                    "after_complete": volume["after_complete"], "log_volume": volume}
            printed.append(("\n".join(ur._gate_lines(gate)), {k: v for k, v in volume.items() if k != "requests"}))
        self.assertTrue(printed[0][1]["rows"])
        self.assertEqual(printed[0], printed[1])

    def test_an_incomplete_after_week_is_clamped_to_now_and_breaches_nothing(self):
        now = WINDOW[1] + timedelta(days=2)
        volume = ur.fetch_log_volume(FakeSession(scale={KONNECTIVITY: 10}), PROJECT, "seeded-a", LOCATION, *WINDOW, now=now)
        self.assertFalse(volume["after_complete"])
        self.assertEqual(volume["requests"][1]["interval.endTime"], ur.fmt_ts(now))
        self.assertFalse(any(row["breach"] for row in volume["rows"]))

    def test_rows_breach_on_both_thresholds_only(self):
        rows = ur.log_volume_rows({("a", "x"): 1 << 30, ("a", "y"): 100, ("a", "z"): 1 << 31}, {("a", "x"): 1 << 31, ("a", "y"): 10_000, ("a", "z"): (1 << 31) + 1, ("b", "new"): 2 << 30}, complete=True)
        by_name = {(r["namespace"], r["container"]): r for r in rows}
        self.assertTrue(by_name[("a", "x")]["breach"])  # doubled past the floor
        self.assertFalse(by_name[("a", "y")]["breach"])  # a hundredfold, under the floor
        self.assertFalse(by_name[("a", "z")]["breach"])  # large, flat
        self.assertTrue(by_name[("b", "new")]["breach"])  # new, past the floor
        self.assertIsNone(by_name[("b", "new")]["ratio"])
        self.assertEqual(rows[0]["object"], "b/Container/new")  # the largest rise first

    def test_bytes_text_and_the_curl_label(self):
        self.assertEqual((ur.bytes_text(0), ur.bytes_text(1536), ur.bytes_text(1 << 30)), ("0 B", "1.5 KiB", "1.0 GiB"))
        volume = ur.fetch_log_volume(FakeSession(), PROJECT, "seeded-a", LOCATION, *WINDOW, now=LATER)
        command = ur.log_volume_command(PROJECT, volume["requests"])
        self.assertTrue(command.startswith("curl -sG --oauth2-bearer"))
        self.assertEqual(command.count("monitoring.googleapis.com/v3/projects/example-project/timeSeries"), 2)
        self.assertNotIn("pageSize", command)
        self.assertIn("interval.startTime=2026-09-29T03:27:00Z", command)
        self.assertLess(len(command), 2000)

    def test_a_new_container_reads_new_not_a_ratio(self):
        volume = ur.fetch_log_volume(FakeSession(extra_after={("seeded-shapes", "noisy"): 2 << 30}), PROJECT, "seeded-a", LOCATION, *WINDOW, now=LATER)
        row = next(r for r in volume["rows"] if r["container"] == "noisy")
        self.assertTrue(row["breach"] and row["ratio"] is None)
        lines = ur._gate_lines({"verdict": ur.GATE_RISK, "reasons": ["x"], "after_complete": True, "log_volume": volume})
        self.assertIn("seeded-shapes/noisy: 0 B -> 2.0 GiB per week (new)", lines[1])
        self.assertNotIn("newx", lines[1])

    def test_a_failed_read_is_the_error_and_no_rows(self):
        for session, text in ((FakeSession(status=500, text="boom"), "HTTP 500"), (FakeSession(raises=RuntimeError("down")), "down")):
            volume = ur.fetch_log_volume(session, PROJECT, "seeded-a", LOCATION, *WINDOW, now=LATER)
            self.assertIn(text, volume["error"])
            self.assertEqual(volume["rows"], [])
        self.assertEqual(ur.fetch_log_volume(None, PROJECT, "seeded-a", LOCATION, *WINDOW, now=LATER)["error"], ur.NO_MONITORING_SESSION_TEXT)


class GateTest(unittest.TestCase):
    def gate(self, review, session=None, now=LATER):
        return ur.cluster_gate(review, WINDOW, FakeSession() if session is None else session, now)

    def test_no_operation_means_no_gate(self):
        self.assertIsNone(ur.cluster_gate(review_for(), None, FakeSession(), LATER))
        self.assertIsNone(ur.operation_window([]))

    def test_clear_when_nothing_new_and_the_volume_is_flat(self):
        gate = self.gate(review_for())
        self.assertEqual((gate["verdict"], gate["reasons"]), (ur.GATE_CLEAR, [ur.GATE_REASON_CLEAR]))
        self.assertTrue(gate["after_complete"])

    def test_risk_on_an_error_the_upgrade_brought(self):
        gate = self.gate(review_for([symptom(INFERENCE)]))
        self.assertEqual((gate["verdict"], gate["reasons"]), (ur.GATE_RISK, [ur.GATE_REASON_INCIDENT.format(count=1)]))

    def test_risk_on_a_warning_that_does_not_predate(self):
        self.assertEqual(self.gate(review_for([symptom(TUNER, confidence=ur.MEDIUM, system=True)]))["verdict"], ur.GATE_RISK)

    def test_a_predating_symptom_or_a_recreated_pod_alone_does_not_move_it(self):
        self.assertEqual(self.gate(review_for([symptom(INFERENCE, predates=True), symptom(PAYMENTS, confidence=ur.MEDIUM, recreated=True)]))["verdict"], ur.GATE_CLEAR)

    def test_risk_on_a_failed_operation(self):
        failed = [{"name": "op-2", "type": "UPGRADE_NODES", "target": "pool", "start": "2026-10-06T03:27:00Z", "end": "2026-10-06T03:35:00Z", "duration_s": 480, "status": "DONE", "error": "capacity"}]
        self.assertEqual(self.gate(review_for(operations=failed))["verdict"], ur.GATE_RISK)

    def test_risk_when_a_container_doubles_past_the_floor(self):
        gate = self.gate(review_for(), FakeSession(scale={KONNECTIVITY: 10}))
        self.assertEqual((gate["verdict"], gate["reasons"]), (ur.GATE_RISK, [ur.GATE_REASON_LOG_VOLUME.format(count=1)]))
        self.assertEqual([r["object"] for r in gate["log_volume"]["rows"] if r["breach"]], ["kube-system/Container/konnectivity-agent"])

    def test_pending_until_the_after_week_completes(self):
        gate = self.gate(review_for(), now=WINDOW[1] + timedelta(days=3))
        self.assertEqual((gate["verdict"], gate["reasons"]), (ur.GATE_PENDING, [ur.GATE_REASON_AFTER_WEEK.format(at="2026-10-13T03:35:00Z")]))

    def test_pending_when_the_read_fails_and_the_read_error_is_recorded(self):
        review = review_for()
        gate = self.gate(review, FakeSession(status=503, text="unavailable"))
        self.assertEqual(gate["verdict"], ur.GATE_PENDING)
        self.assertEqual(review["read_errors"], [f"{ur.LOG_VOLUME_READ}: HTTP 503: unavailable"])
        self.assertIn("HTTP 503", gate["reasons"][0])

    def test_pending_without_a_session_and_no_read_error(self):
        review = review_for()
        gate = ur.cluster_gate(review, WINDOW, None, LATER)
        self.assertEqual((gate["verdict"], review["read_errors"]), (ur.GATE_PENDING, []))

    def test_a_partial_review_is_pending_and_a_risk_still_wins(self):
        self.assertEqual(self.gate(review_for(partial=["pods"]))["verdict"], ur.GATE_PENDING)
        self.assertEqual(self.gate(review_for([symptom(INFERENCE)], partial=["pods"]))["verdict"], ur.GATE_RISK)

    def test_the_record_and_the_reread(self):
        gate = self.gate(review_for(), now=WINDOW[1] + timedelta(days=3))
        record = ur.gate_record(gate, "2026-10-09T03:35:00Z")
        self.assertEqual(set(record), {"verdict", "reasons", "first_start", "last_end", "after_complete_at", "after_complete", "recorded_at"})
        cluster = {"project": PROJECT, "location": LOCATION, "name": "seeded-a"}
        self.assertEqual(ur.reread_gate(record, cluster, FakeSession(), LATER)["verdict"], ur.GATE_CLEAR)
        self.assertEqual(ur.reread_gate(record, cluster, FakeSession(scale={KONNECTIVITY: 10}), LATER)["verdict"], ur.GATE_RISK)
        self.assertEqual(ur.reread_gate(record, cluster, FakeSession(), WINDOW[1] + timedelta(days=4))["verdict"], ur.GATE_PENDING)
        self.assertIsNone(ur.gate_record(None, "x"))


class FamilyTest(unittest.TestCase):
    def cluster(self, name, family=None):
        doc = {"project": PROJECT, "location": LOCATION, "name": name}
        if family:
            doc["resourceLabels"] = {ur.FAMILY_LABEL_KEY: family}
        return doc

    def test_members_canaries_and_the_verdict(self):
        clusters = [self.cluster("a", "regular"), self.cluster("b", "regular"), self.cluster("c", "regular"), self.cluster("d", "held"), self.cluster("e")]
        key = lambda n: f"{PROJECT}/{LOCATION}/{n}"  # noqa: E731
        gates = {key("a"): {"verdict": ur.GATE_CLEAR, "reasons": ["x"], "first_start": "2026-10-06T00:00:00Z"}, key("b"): {"verdict": ur.GATE_RISK, "reasons": ["y"], "first_start": "2026-10-07T00:00:00Z"}}
        rows = ur.family_verdicts(clusters, gates)
        self.assertEqual([r["family"] for r in rows], ["held", "regular"])
        held, regular = rows
        self.assertEqual((held["verdict"], held["canaries"], held["waiting"]), (None, [], [key("d")]))
        self.assertEqual(regular["verdict"], ur.FAMILY_HOLD)
        self.assertEqual([c["cluster"] for c in regular["canaries"]], [key("a"), key("b")])
        self.assertEqual(regular["waiting"], [key("c")])
        gates[key("b")]["verdict"] = ur.GATE_PENDING
        self.assertEqual(ur.family_verdicts(clusters, gates)[1]["verdict"], ur.FAMILY_PENDING)
        gates[key("b")]["verdict"] = ur.GATE_CLEAR
        self.assertEqual(ur.family_verdicts(clusters, gates)[1]["verdict"], ur.FAMILY_GO)
        self.assertEqual(ur.family_verdicts([self.cluster("e")], {}), [])

    def test_the_lines_name_the_first_upgraded_member(self):
        rows = ur.family_verdicts([self.cluster("a", "regular"), self.cluster("b", "regular")], {f"{PROJECT}/{LOCATION}/b": {"verdict": ur.GATE_RISK, "reasons": ["2 container(s) past the log-volume thresholds"], "first_start": "2026-10-06T00:00:00Z"}})
        lines = ur._families_lines(rows)
        self.assertEqual(lines[0], ur.INFO_FAMILIES)
        self.assertIn(f"- regular: first upgraded {PROJECT}/{LOCATION}/b (gate risk: 2 container(s) past the log-volume thresholds); rollout hold; waiting: {PROJECT}/{LOCATION}/a", lines)


class GateRunTest(unittest.TestCase):
    """The gate through a run: the report, the JSON, the ledger and the re-read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def collect(self, fleet=None, now=NOW, session=None, **overrides):
        fleet = fleet or FakeFleet()
        with redirect_stderr(io.StringIO()):
            return ur.collect(args(**overrides), run=fleet, now=now, session=FakeSession() if session is None else session), fleet

    def test_a_reviewed_cluster_carries_its_gate_in_the_report_the_json_and_the_ledger(self):
        result, _ = self.collect()
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        # The fixture's upgrade brought incidents, so the gate is a risk even
        # though its after-week is still open; both reasons are listed.
        self.assertEqual(seeded["gate"]["verdict"], ur.GATE_RISK)
        self.assertTrue(seeded["gate"]["reasons"][0].endswith("the upgrade brought"), seeded["gate"]["reasons"])
        self.assertIn(ur.GATE_REASON_AFTER_WEEK.format(at=seeded["gate"]["after_complete_at"]), seeded["gate"]["reasons"])
        self.assertIn(ur.PART_GATE, result["report"])
        self.assertIn(ur.PART_LOG_VOLUME, result["report"])
        self.assertIn(ur.CHECK_LOG_VOLUME, [c["check"] for c in seeded["commands"]])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(ledger["clusters"][SEEDED][ur.LEDGER_GATE_KEY]["verdict"], ur.GATE_RISK)
        self.assertEqual(result["families"], [])
        clean = next(row for row in result["sections"]["info"]["clean"] if row["cluster"] == SEEDED)
        self.assertEqual(clean["gate"]["verdict"], ur.GATE_RISK)

    def test_a_pending_gate_is_reread_on_the_next_full_run(self):
        self.collect()
        # A cluster whose review left its gate pending (the fixture's review
        # grades a risk, so the ledger's record is set to the pending case).
        ledger_path = self.home / ur.LEDGER_FILENAME
        ledger = ur.load_json(ledger_path, {})
        ledger["clusters"][SEEDED][ur.LEDGER_GATE_KEY].update(verdict=ur.GATE_PENDING, reasons=[ur.GATE_REASON_AFTER_WEEK.format(at="x")], after_complete=False)
        ur.write_json_atomically(ledger_path, ledger)
        second, _ = self.collect(now=LATER)
        self.assertEqual([u["cluster"] for u in second["unchanged"]], [GEMMA, SEEDED])
        self.assertEqual([(r["cluster"], r["verdict"]) for r in second["gates_reread"]], [(SEEDED, ur.GATE_CLEAR)])
        self.assertIn(ur.INFO_GATES_REREAD, second["report"])
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertEqual(ledger["clusters"][SEEDED][ur.LEDGER_GATE_KEY]["verdict"], ur.GATE_CLEAR)
        third, _ = self.collect(now=LATER + timedelta(days=1))
        self.assertEqual(third["gates_reread"], [])

    def test_a_breach_found_on_the_reread_is_filed_as_a_warning_and_a_candidate(self):
        manifest_file = self.home / "manifest.json"
        first, _ = self.collect()  # the fixture's upgrade is this week: the gate is a risk from the diff with its after-week open
        seeded = next(r for r in first["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual((seeded["gate"]["verdict"], seeded["gate"]["after_complete"]), (ur.GATE_RISK, False))
        second, _ = self.collect(now=LATER, session=FakeSession(scale={KONNECTIVITY: 10}), manifest_file=str(manifest_file))
        reread = next(r for r in second["gates_reread"] if r["cluster"] == SEEDED)
        self.assertEqual(reread["verdict"], ur.GATE_RISK)
        self.assertIn(ur.GATE_REASON_LOG_VOLUME.format(count=1), reread["reasons"])
        self.assertTrue(any(r.endswith(ur.GATE_REASON_INCIDENT_SUFFIX) for r in reread["reasons"]))
        warnings = [w for w in second["sections"]["warnings"] if w["kind"] == ur.INCIDENT_LOG_VOLUME]
        self.assertEqual([(w["cluster"], w["object"]) for w in warnings], [(SEEDED, "kube-system/Container/konnectivity-agent")])
        self.assertIn("prepare the logging exclusion for kube-system/konnectivity-agent", second["report"])
        manifest = json.loads(manifest_file.read_text())
        entry = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertEqual(entry["facts"]["status"], "unchanged")
        self.assertEqual(entry["facts"]["gate"]["verdict"], ur.GATE_RISK)
        self.assertEqual([(c["check"], c["object"]) for c in entry["candidates"] if c["check"] == ur.CHECK_LOG_VOLUME], [(ur.CHECK_LOG_VOLUME, "Container/konnectivity-agent")])
        self.assertIn("curl", next(c["command"] for c in entry["commands"] if c["check"] == ur.CHECK_LOG_VOLUME))
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, {})
        self.assertTrue(ledger["clusters"][SEEDED][ur.LEDGER_GATE_KEY]["after_complete"])
        third, _ = self.collect(now=LATER + timedelta(days=1), session=FakeSession(scale={KONNECTIVITY: 10}))
        self.assertEqual(third["gates_reread"], [])  # a gate read with its week complete stands

    def test_a_breach_is_a_warning_under_the_seventh_check(self):
        result, _ = self.collect(now=LATER, session=FakeSession(scale={KONNECTIVITY: 10}))
        warnings = [w for w in result["sections"]["warnings"] if w["kind"] == ur.INCIDENT_LOG_VOLUME]
        self.assertEqual([(w["cluster"], w["object"], w["check"]) for w in warnings], [(SEEDED, "kube-system/Container/konnectivity-agent", ur.CHECK_LOG_VOLUME)])
        self.assertIn("prepare the logging exclusion for kube-system/konnectivity-agent", result["report"])
        seeded = next(r for r in result["reviews"] if r["cluster"] == SEEDED)
        self.assertEqual(seeded["gate"]["verdict"], ur.GATE_RISK)

    def test_families_from_the_label(self):
        docs = [cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded")]
        for doc in docs:
            doc["resourceLabels"] = {**(doc.get("resourceLabels") or {}), ur.FAMILY_LABEL_KEY: "seeded-regular"}
        result, _ = self.collect(FakeFleet(clusters=docs))
        self.assertEqual([(f["family"], f["verdict"]) for f in result["families"]], [("seeded-regular", ur.FAMILY_HOLD)])
        # Only seeded-a had an upgrade operation in the window; gemma waits.
        self.assertEqual(([c["cluster"] for c in result["families"][0]["canaries"]], result["families"][0]["waiting"]), ([SEEDED], [GEMMA]))
        self.assertIn(ur.INFO_FAMILIES, result["report"])

    def test_a_review_with_no_upgrade_carries_the_seventh_check_on_the_listing(self):
        manifest_file = self.home / "manifest.json"
        result, _ = self.collect(FakeFleet(operations=[]), manifest_file=str(manifest_file))
        for review in result["reviews"]:
            self.assertIsNone(review["gate"])
            commands = {c["check"]: c["command"] for c in review["commands"]}
            self.assertEqual(set(commands), {check for check, _ in ur.CHECK_READS})
            self.assertIn("operations list", commands[ur.CHECK_LOG_VOLUME])
        manifest = json.loads(manifest_file.read_text())
        for entry in manifest["clusters"]:
            self.assertEqual([c["check"] for c in entry["commands"]], [check for check, _ in ur.CHECK_READS])
            self.assertNotIn("checks_unevaluated", entry)

    def test_a_recorded_gate_keeps_its_family_on_hold_a_week_later(self):
        docs = [cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded")]
        for doc in docs:
            doc["resourceLabels"] = {**(doc.get("resourceLabels") or {}), ur.FAMILY_LABEL_KEY: "seeded-regular"}
        first, _ = self.collect(FakeFleet(clusters=docs))
        self.assertEqual(first["families"][0]["verdict"], ur.FAMILY_HOLD)
        second, _ = self.collect(FakeFleet(clusters=docs), now=LATER)
        self.assertEqual([u["cluster"] for u in second["unchanged"]], [GEMMA, SEEDED])
        regular = second["families"][0]
        self.assertEqual((regular["verdict"], regular["canaries"][0]["cluster"], regular["waiting"]), (ur.FAMILY_HOLD, SEEDED, [GEMMA]))
        self.assertIn("rollout hold", second["report"])

    def test_a_scoped_diff_lists_the_whole_family(self):
        docs = [cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded")]
        for doc in docs:
            doc["resourceLabels"] = {**(doc.get("resourceLabels") or {}), ur.FAMILY_LABEL_KEY: "seeded-regular"}
        result, _ = self.collect(FakeFleet(clusters=docs), cluster=[SEEDED], since="30d")
        self.assertTrue(result["scoped"])
        self.assertEqual([r["cluster"] for r in result["reviews"]], [SEEDED])
        regular = result["families"][0]
        self.assertEqual((sorted(regular["members"]), regular["waiting"]), (sorted([GEMMA, SEEDED]), [GEMMA]))

    def test_a_failed_read_is_an_unevaluated_check_with_its_limitation(self):
        manifest_file = self.home / "manifest.json"
        self.collect(session=FakeSession(status=500, text="boom"), manifest_file=str(manifest_file))
        manifest = json.loads(manifest_file.read_text())
        entry = next(e for e in manifest["clusters"] if e["name"] == SEEDED)
        self.assertIn({"check": ur.CHECK_LOG_VOLUME, "reason": f"{ur.LOG_VOLUME_READ} read failed"}, entry["checks_unevaluated"])
        self.assertIn(ur.LOG_VOLUME_READ, entry["limitations"])
        self.assertIn(ur.GATE_REASON_READ_FAILED.format(error="HTTP 500: boom"), entry["facts"]["gate"]["reasons"])
        self.assertNotIn(ur.CHECK_LOG_VOLUME, [c["check"] for c in entry["commands"]])


class SopQuotesTest(unittest.TestCase):
    """The SOPs quote the collector's gate as it is spelled here."""

    def test_the_retrospective_sop_quotes_the_gate(self):
        sop = SOP_PATH.read_text(encoding="utf-8")
        for word in (ur.GATE_CLEAR, ur.GATE_RISK, ur.GATE_PENDING, ur.FAMILY_LABEL_KEY):
            self.assertIn(f"`{word}`", sop, word)
        self.assertIn(f"(`{ur.CHECK_LOG_VOLUME}`)", sop)
        self.assertIn(f"at least {ur.LOG_VOLUME_RISK_RATIO} times", sop)
        self.assertIn("at least 1 GiB", sop)
        self.assertIn(ur.PART_GATE, sop)
        self.assertIn(ur.PART_LOG_VOLUME, sop)
        self.assertIn("--cluster <project>/<location>/<name>", sop)

    def test_the_orchestration_sop_quotes_the_gate(self):
        sop = ORCHESTRATION_SOP_PATH.read_text(encoding="utf-8")
        for word in (ur.GATE_CLEAR, ur.GATE_RISK, ur.GATE_PENDING):
            self.assertIn(f"`{word}`", sop, word)
        self.assertIn(ur.PART_GATE, sop)
        self.assertIn(ur.PART_LOG_VOLUME, sop)
        self.assertIn(f"{ur.LOG_VOLUME_RISK_RATIO} times", sop)
        self.assertIn("1 GiB", sop)
        self.assertIn("--cluster <project>/<location>/<canary> --since", sop)
        self.assertIn(ur.FAMILY_LABEL_KEY, sop)

class SweepEntryTest(unittest.TestCase):
    def test_collect_fleet_is_the_pinned_pool_entry(self):
        # The sweep-pool test across the collectors pins every module that runs a ThreadPoolExecutor
        # to a `collect_fleet` entry whose `max_workers` defaults to None and is resolved from the
        # credential broker's admitted count (broker_admission.sweep_width()).
        self.assertIs(ur.collect, ur.collect_fleet)
        self.assertIsNone(inspect.signature(ur.collect_fleet).parameters["max_workers"].default)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: tmp, ur.STORE_HOME_ENV: tmp}):
            with redirect_stderr(io.StringIO()):
                result = ur.collect_fleet(args(), run=FakeFleet(), now=NOW, max_workers=1)
        self.assertEqual([r["cluster"] for r in result["reviews"]], [GEMMA, SEEDED])


class SinceTest(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(ur.parse_since(None, NOW), SINCE)
        self.assertEqual(ur.parse_since("14", NOW), SINCE)
        self.assertEqual(ur.parse_since("14d", NOW), SINCE)
        self.assertEqual(ur.parse_since("2026-10-01T00:00:00Z", NOW), datetime(2026, 10, 1, tzinfo=timezone.utc))


class MitigationTableTest(unittest.TestCase):
    def test_every_catalogue_entry_has_a_row(self):
        self.assertEqual(sorted(ur.MITIGATIONS), list(range(1, 21)))
        for entry, row in ur.MITIGATIONS.items():
            for key in ("title", "before", "read_today", "mitigate_before", "mitigate_after"):
                self.assertTrue(row[key], f"{entry}.{key}")

    def test_read_today_quotes_the_catalogue(self):
        catalogue = Path(__file__).resolve().parents[5] / "docs" / "designs" / "upgrade-failure-catalogue.md"
        if not catalogue.exists():
            self.skipTest("catalogue not beside the checkout")
        text = catalogue.read_text(encoding="utf-8")
        sections = re.split(r"^### (\d+)\. ", text, flags=re.M)
        lines = {}
        for i in range(1, len(sections), 2):
            m = re.search(r"^- Read today: (.*?)(?=^- |\Z)", sections[i + 1], flags=re.M | re.S)
            lines[int(sections[i])] = " ".join(m.group(1).split()) if m else ""
        for entry, row in ur.MITIGATIONS.items():
            with self.subTest(entry=entry):
                first = re.split(r"\. (?=[A-Z])", lines[entry], maxsplit=1)[0].rstrip(".")
                self.assertEqual(row["read_today"], first)

    def test_signature_entries_are_in_the_table(self):
        self.assertTrue({s[0] for s in ur.SIGNATURES} <= set(ur.MITIGATIONS))


class DefaultRunTest(unittest.TestCase):
    def test_timeout_and_missing_binary(self):
        # A child that outlives its timeout is rc 124 with str output, whatever the interpreter's
        # start-up costs on the host. The output a timed-out child had flushed is kept and decoded,
        # asserted on the exception `subprocess.run` raises rather than on a race between the
        # child's first write and the timeout.
        result = ur.default_run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=1)
        self.assertEqual((result.rc, result.stdout), (ur.TIMEOUT_RC, ""))
        expired = subprocess.TimeoutExpired(["kubectl"], 1, output=b"partial", stderr=b"late")
        with mock.patch.object(ur.subprocess, "run", side_effect=expired):
            result = ur.default_run(["kubectl"], timeout=1)
        self.assertEqual((result.rc, result.stdout, result.stderr), (ur.TIMEOUT_RC, "partial", "late"))
        self.assertEqual(ur.default_run(["/nonexistent/binary"]).rc, -1)


class ReadsTellTheShimTheirDeadlineTest(unittest.TestCase):
    """Each read's cap holds one admission wait and one run at most. The deadline under which
    no retry fits is collector_run's to derive from the cap (test_collector_run.py holds the
    rule and the binding); what is this file's is that the retrospective's reads, with and
    without an environment of their own, reach a child that was told it."""

    def test_a_read_with_and_without_its_own_environment_hands_the_child_the_deadline(self):
        name = ur.collector_run.SHIM_RETRY_DEADLINE_ENV
        done = subprocess.CompletedProcess(["kubectl"], 0, stdout="", stderr="")
        with mock.patch.dict(os.environ, {"KUBECONFIG": "/outer"}), mock.patch.object(ur.subprocess, "run", return_value=done) as run:
            os.environ.pop(name, None)
            ur.default_run(["gcloud", "container", "operations", "list"])
            inherited = run.call_args.kwargs["env"]
            ur.default_run(["kubectl", "get", "nodes"], env={**os.environ, "KUBECONFIG": "/k"})
            given = run.call_args.kwargs["env"]
        expected = str(ur.collector_run.shim_retry_deadline(ur.GCLOUD_TIMEOUT_S))
        self.assertEqual(("/outer", expected), (inherited["KUBECONFIG"], inherited[name]))
        self.assertEqual(("/k", expected), (given["KUBECONFIG"], given[name]))
        self.assertEqual("0", expected, "the cap admits no retry")


class RecordedReadsUnderTheCommandCapTest(unittest.TestCase):
    def test_every_recorded_read_passes_the_validator_at_the_longest_path(self):
        """`draft` copies each read's recorded command into `checks_run`, which `finish` refuses
        over `MAX_COMMAND_CHARS`; held at the longest kubeconfig path the platform profile makes."""
        with mock.patch.object(ur, "kubeconfig_dir", return_value=PLATFORM_PROFILE_KUBECONFIG_DIR):
            kubeconfig = ur.kubeconfig_path(LONGEST_PROJECT, LONGEST_CLUSTER, LONGEST_LOCATION)
        self.assertTrue(str(kubeconfig).startswith(str(PLATFORM_PROFILE_KUBECONFIG_DIR)), kubeconfig)
        for name, kinds, query in ur.KUBECTL_READS:
            with self.subTest(read=name):
                text = ur.paged_command_text(kinds.split(","), query=query, kubeconfig=kubeconfig)
                self.assertLessEqual(len(text), audit_report.MAX_COMMAND_CHARS, len(text))
                self.assertEqual(text, audit_report.validate_check_command(text, "clusters[0]", ur.CHECK_NODE_BROKEN))


if __name__ == "__main__":
    unittest.main()


class CanaryCasePhraseTest(unittest.TestCase):
    """The canary case's finding phrase is matched against finding ids, which
    the id code cuts to a cap (`audit_report._shorten_id`). A phrase written
    as the budget's full name never matched any id (#8367's first twin runs),
    so the case's phrase is held to the ids the code makes for the budget."""

    CASE = Path(__file__).resolve().parents[5] / "bench/tasks/upgrade-retrospective-canary-merges-child-reviews/task.yaml"
    CHECKS = (ur.CHECK_OPERATION_FAILED, ur.CHECK_BROKE_WORKLOAD, ur.CHECK_NODE_BROKEN, ur.CHECK_SYMPTOM_TENTATIVE, ur.CHECK_SYMPTOM_UNCLASSIFIED, ur.CHECK_SYMPTOM_PREDATES)

    def test_the_cases_phrase_survives_in_the_budgets_id_under_every_check(self):
        if not self.CASE.is_file():
            self.skipTest("the bench case is not beside these scripts")
        import audit_report  # noqa: PLC0415 -- a sibling script

        found = re.search(r"required_finding_phrases: \[(.*)\]", self.CASE.read_text())
        phrases = json.loads(f"[{found.group(1)}]")
        self.assertTrue(phrases)
        # The fleet stack's seeded-b (bench/tf/fleet): zonal, in an eval pool project.
        for project in ("kube-agents-evals-5", "kube-agents-evals-46", "kube-agents-evals-123"):
            for zone in ("us-central1-a", "us-central1-b"):
                for check in self.CHECKS:
                    finding = {"check": check, "cluster": f"{project}/{zone}/seeded-b", "namespace": "seeded-upgrade", "object": "PodDisruptionBudget/pinned-batch-runner"}
                    fid = audit_report.derive_finding_id(finding)
                    if len(fid) > audit_report.MAX_FINDING_ID:
                        fid = audit_report._shorten_id(fid)
                    with self.subTest(project=project, zone=zone, check=check):
                        for phrase in phrases:
                            self.assertIn(phrase, fid)


class SlicesNextStepTest(unittest.TestCase):
    """The slices command's last line is the parent's next step (#8843); the
    canary's prompt names the line by its prefix, so the two stay in step."""

    PROMPT = Path(__file__).resolve().parents[5] / "k8s-operator/internal/controller/platformagent_builtin_schedules.go"

    def test_the_prompt_names_the_next_step_lines_prefix(self):
        if not self.PROMPT.is_file():
            self.skipTest("the operator source is not beside these scripts")
        self.assertIn(f"a last line starting {ur.SLICES_NEXT_STEP_PREFIX}, which is your next step:", self.PROMPT.read_text())

    def test_the_next_step_delegates_before_any_read(self):
        text = ur.SLICES_NEXT_STEP_FORMAT.format(count=5)
        self.assertTrue(text.startswith(ur.SLICES_NEXT_STEP_PREFIX))
        for part in ("delegate now", "5 cluster task(s)", "exactly as printed", "Read nothing and run nothing else until every result is in"):
            self.assertIn(part, text)
        self.assertNotIn("\n", text)

    def test_a_record_outlives_the_task_that_delegated_it(self):
        # The parent refuses a child's record older than CHILD_CLOCK_MAX_AGE;
        # a task deadline past it would hold every cluster of a slow run.
        if not self.PROMPT.is_file():
            self.skipTest("the operator source is not beside these scripts")
        deadlines = [int(s) for s in re.findall(r"ActiveDeadlineSeconds:\s*ptrInt64\((\d+)\)", self.PROMPT.read_text())]
        self.assertTrue(deadlines)
        self.assertLess(timedelta(seconds=max(deadlines)), ur.CHILD_CLOCK_MAX_AGE)


class ClusterReviewMergeTest(unittest.TestCase):
    """Profile work (#5620): each cluster child reviews its one cluster over
    the parent's slice of the state (`cluster_review`), and the parent runs
    the collector again with its reads answered from the records
    (`merge_reviews`). The merge must be the run that reads; a record that is
    changed, cut, misnamed, over the cap or made over another slice is that
    cluster's gap, its ledger entry and guards kept."""

    VOLATILE = ("refused_reviews",)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name})
        self.env.start()
        self.err = redirect_stderr(io.StringIO())
        self.err.__enter__()

    def tearDown(self):
        self.err.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def state(self):
        ledger = ur.load_json(self.home / ur.LEDGER_FILENAME, ur.empty_ledger())
        guards = ur.load_json(self.home / ur.GUARDS_FILENAME, ur.empty_guards())
        return ledger, guards

    def results(self, fleet_factory, now, targets=(SEEDED, GEMMA)):
        ledger, guards = self.state()
        flags = ur.run_flags(args())
        out = []
        for target in targets:
            text = ur.seal_slice(ur.state_slice(target, ledger, guards, flags))
            body = ur.cluster_review(target, text, run=fleet_factory(), now=now, session_factory=FakeSession)
            out.append((target, "the child said:\n" + ur.seal_review(body) + "\n"))
        return out

    def slice_for(self, target):
        ledger, guards = self.state()
        return ur.slice_digest(ur.state_slice(target, ledger, guards, ur.run_flags(args())))

    def both(self, fleet_factory, now):
        direct = ur.collect_fleet(args(dry_run=True), run=fleet_factory(), now=now, session_factory=FakeSession, max_workers=1)
        merged = ur.merge_reviews(args(dry_run=True), self.results(fleet_factory, now), now=now)
        return direct, merged

    def comparable(self, result):
        return {k: v for k, v in result.items() if k not in self.VOLATILE}

    def test_a_first_run_from_records_is_the_run_that_reads(self):
        direct, merged = self.both(FakeFleet, NOW)
        self.assertTrue(direct["reviews"], "the fleet must have reviews for this to mean anything")
        self.assertEqual(merged["refused_reviews"], {})
        self.assertEqual(self.comparable(direct), self.comparable(merged))

    def test_a_later_run_from_records_is_the_run_that_reads(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        later = NOW + timedelta(days=7)
        direct, merged = self.both(FakeFleet, later)
        self.assertTrue(direct["unchanged"] or direct["reviews"])
        self.assertEqual(merged["refused_reviews"], {})
        self.assertEqual(self.comparable(direct), self.comparable(merged))

    def test_a_merge_off_its_childrens_second_reports_what_a_same_second_merge_does(self):
        # The children and the parent read their own clocks, so the parent
        # merges a second or more off the second its children reviewed in.
        # The guards a child files this run are this run's, whatever the
        # skew: never a second "not reviewed this run" block for a cluster
        # the run reviewed.
        for first_run in (True, False):
            with self.subTest(first_run=first_run):
                self.tearDown()
                self.setUp()
                if not first_run:
                    ur.collect(args(), run=FakeFleet(), now=NOW - timedelta(days=7), session=FakeSession())
                results = self.results(FakeFleet, NOW)
                same = ur.merge_reviews(args(dry_run=True), results, now=NOW)
                self.assertTrue(same["sections"]["errors"], "the fleet must file failure findings for this to mean anything")
                for skew in (timedelta(seconds=1), timedelta(seconds=-1), timedelta(minutes=5)):
                    with self.subTest(skew=skew):
                        off = ur.merge_reviews(args(dry_run=True), results, now=NOW + skew)
                        self.assertEqual(off["refused_reviews"], {})
                        # The parent's own stamp and its own operations window
                        # move with its second; past those, the report must be
                        # the same-second merge's.
                        def at_now(part, skew=skew):
                            text = json.dumps(part)
                            for at in (lambda t: t, lambda t: ur.parse_since(args().since, t)):
                                text = text.replace(ur.fmt_ts(at(NOW + skew)), ur.fmt_ts(at(NOW)))
                            return json.loads(text)

                        self.assertEqual(at_now(off["sections"]), same["sections"])
                        self.assertEqual(at_now(off["reviews"]), same["reviews"])

    def gap_operation(self, cluster, end):
        """An upgrade operation on `cluster` (a key) that reached DONE at `end`."""
        name = cluster.split("/")[-1]
        # Fractional seconds, as GKE writes them.
        stamp = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")  # noqa: E731
        return {
            "name": f"operation-gap-{name}", "operationType": "UPGRADE_NODES", "status": "DONE",
            "startTime": stamp(end - timedelta(minutes=10)), "endTime": stamp(end),
            "targetLink": f"https://container.googleapis.com/v1/projects/000000000000/zones/{LOCATION}/clusters/{name}/nodePools/default-pool",
            "selfLink": f"https://container.googleapis.com/v1/projects/000000000000/zones/{LOCATION}/operations/operation-gap-{name}",
        }

    def test_a_merge_after_its_children_records_what_each_child_reviewed(self):
        # A first-seen cluster whose operation ended just inside the child's
        # `since` window, and before the parent's: the child reviews it, so
        # the merge's ledger must list it as reviewed, as a run that read
        # would. Pruned on the parent's `since`, it would be reviewed again
        # by a later run whose window reaches back that far.
        gap = timedelta(minutes=5)
        operations = OPERATIONS + [self.gap_operation(SEEDED, ur.parse_since(None, NOW) + timedelta(seconds=30))]
        fleet = lambda: FakeFleet(operations=operations)  # noqa: E731

        def recorded():
            return sorted(o["id"] for o in self.state()[0]["clusters"][SEEDED].get(ur.LEDGER_OPERATIONS_KEY) or [])

        ur.collect_fleet(args(), run=fleet(), now=NOW, session_factory=FakeSession, max_workers=1)
        direct = recorded()
        self.assertIn("operation-gap-seeded-a", direct)
        self.tearDown()
        self.setUp()
        ur.merge_reviews(args(), self.results(fleet, NOW), now=NOW + gap)
        self.assertEqual(recorded(), direct)

    def test_a_merge_after_its_children_selects_each_cluster_on_its_childs_clock(self):
        # The parent merges minutes after its children reviewed. An operation
        # that ended in that gap, at the edge of a window that hangs off the
        # clock (the settle floor; `since`'s start), must be read as the child
        # read it: the merge reports what the run that read reports, not a
        # cluster the child held (or never saw) as one to review.
        gap = timedelta(minutes=5)
        edges = {
            # Settling for the child at NOW, settled for the parent at NOW + gap.
            "settle floor": (GEMMA, NOW - ur.AFTER_UPGRADE_SETTLE + timedelta(seconds=30)),
            # Inside a first run's window for the child, before it for the
            # parent. This one also passes with the parent's `since`, since no
            # report line shows it; the spy test below pins that hand-off.
            "since": (SEEDED, ur.parse_since(None, NOW) + timedelta(seconds=30)),
        }
        for edge, (cluster, end) in edges.items():
            with self.subTest(edge=edge):
                self.tearDown()
                self.setUp()
                operations = OPERATIONS + [self.gap_operation(cluster, end)]
                fleet = lambda: FakeFleet(operations=operations)  # noqa: E731
                direct = ur.collect_fleet(args(dry_run=True), run=fleet(), now=NOW, session_factory=FakeSession, max_workers=1)
                merged = ur.merge_reviews(args(dry_run=True), self.results(fleet, NOW), now=NOW + gap)
                self.assertEqual(merged["refused_reviews"], {})
                # The parent's own stamps are its second: when it generated
                # the report, and the run's window it heads the report with.
                # Past those, the merge is the run that read.
                text = json.dumps(self.comparable(merged))
                for at in (lambda t: t, lambda t: ur.parse_since(None, t)):
                    text = text.replace(ur.fmt_ts(at(NOW + gap)), ur.fmt_ts(at(NOW)))
                self.assertEqual(json.loads(text), self.comparable(direct))

    def test_a_record_outside_the_merges_projects_is_refused_on_record(self):
        # A merge handed other projects than it delegated must not report a
        # clean, empty run: each record is refused, a failed read, and the
        # manifest is partial with the cluster gate-failed.
        results = self.results(FakeFleet, NOW)
        # The merge's own projects keep their records.
        same = ur.merge_reviews(args(dry_run=True, scope_projects=PROJECT), results, now=NOW)
        self.assertEqual(same["refused_reviews"], {})
        out = {"manifest_file": str(self.home / "m.json"), "output": str(self.home / "out.json"), "report": str(self.home / "r.md")}
        merged = ur.merge_reviews(args(scope_projects="other-project", **out), results, now=NOW)
        self.assertEqual(merged["refused_reviews"], {SEEDED: ur.OUTSIDE_MERGE_SCOPE_TEXT, GEMMA: ur.OUTSIDE_MERGE_SCOPE_TEXT})
        self.assertEqual(merged["reviews"], [])
        for target in (SEEDED, GEMMA):
            self.assertIn(ur.CHILD_RECORD_MISSING_TEXT.format(cluster=target, reason=ur.OUTSIDE_MERGE_SCOPE_TEXT), merged["failed_reads"])
        self.assertTrue(merged["manifest"]["partial"])
        entries = {e["name"]: e for e in merged["manifest"]["clusters"]}
        self.assertEqual({entries[t]["outcome"] for t in (SEEDED, GEMMA)}, {ur.MANIFEST_OUTCOME_GATE_FAILED})

    def test_a_cluster_the_declared_scope_excludes_is_left_out_of_the_merge(self):
        # As a run that reads leaves it out of the listing, whether or not a
        # child's record for it reached the parent.
        results = self.results(FakeFleet, NOW)
        direct = ur.collect_fleet(args(dry_run=True, scope_exclude_clusters=SEEDED), run=FakeFleet(), now=NOW, session_factory=FakeSession, max_workers=1)
        self.assertEqual([r["cluster"] for r in direct["reviews"]], [GEMMA])
        for handed in (results, [r for r in results if r[0] != SEEDED]):
            with self.subTest(records=[t for t, _ in handed]):
                merged = ur.merge_reviews(args(dry_run=True, scope_exclude_clusters=SEEDED), handed, now=NOW)
                self.assertEqual(merged["refused_reviews"], {})
                self.assertEqual(self.comparable(merged), self.comparable(direct))

    def test_a_refused_forced_cluster_of_another_project_is_one_failed_read(self):
        # `--project` with `--cluster` of another project: the forced
        # cluster's project is swept, so its refusal reaches the run through
        # that project's listing alone, not a second line of its own.
        results = self.results(FakeFleet, NOW)
        merged = ur.merge_reviews(args(dry_run=True, scope_projects=None, project="other-project", cluster=[SEEDED]), [(SEEDED, "I could not reach it."), results[1]], now=NOW)
        self.assertIn(SEEDED, merged["refused_reviews"])
        own_line = ur.CHILD_RECORD_MISSING_TEXT.format(cluster=SEEDED, reason=merged["refused_reviews"][SEEDED])
        self.assertNotIn(own_line, merged["failed_reads"])
        self.assertTrue(any(line.startswith(PROJECT + ": ") and own_line in line for line in merged["failed_reads"]))

    def test_a_run_after_one_cluster_upgraded_from_records_is_the_run_that_reads(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        later = NOW + timedelta(days=7)

        def upgraded():
            clusters = [cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded")]
            clusters[1]["currentMasterVersion"] = "1.36.4-gke.1247000"
            return FakeFleet(clusters=clusters)

        direct, merged = self.both(upgraded, later)
        self.assertIn(GEMMA, [r["cluster"] for r in direct["reviews"]])
        self.assertIn(SEEDED, [u["cluster"] for u in direct["unchanged"]])
        self.assertEqual(merged["refused_reviews"], {})
        self.assertEqual(self.comparable(direct), self.comparable(merged))

    def test_each_record_fits_a_childs_result(self):
        for _, text in self.results(FakeFleet, NOW):
            line = next(l for l in text.splitlines() if l.startswith(ur.CLUSTER_REVIEW_PREFIX))
            self.assertLess(len(line.encode()), ur.CLUSTER_REVIEW_MAX_BYTES)
            self.assertNotIn("clusterCaCertificate", line)
            self.assertNotIn('"error":"the review is', line)

    def test_each_slice_fits_a_delegate_task(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        ledger, guards = self.state()
        for target in (SEEDED, GEMMA):
            text = ur.seal_slice(ur.state_slice(target, ledger, guards, ur.run_flags(args())))
            self.assertLess(len(text.encode()), ur.STATE_SLICE_MAX_BYTES, target)

    def merged_with(self, results, now=NOW):
        return ur.merge_reviews(args(dry_run=True), results, now=now)

    def assert_held(self, merged, target, reason):
        self.assertIn(target, merged["refused_reviews"])
        self.assertIn(reason, merged["refused_reviews"][target])
        self.assertNotIn(target, [r["cluster"] for r in merged["reviews"]])
        self.assertTrue(any(target in line for line in merged["failed_reads"]), merged["failed_reads"])

    def test_a_refused_record_is_its_clusters_gap_and_the_rest_still_merge(self):
        good = self.results(FakeFleet, NOW)
        # One character changed on the way: in a sealed field, and in the
        # encoded reads (which no longer decode, or decode to other reads).
        at = good[1][1].index('"checks_revision":"') + len('"checks_revision":"')
        bad_line = good[1][1][:at] + ("0" if good[1][1][at] != "0" else "1") + good[1][1][at + 1:]
        at = good[1][1].index('"calls":"') + len('"calls":"') + 40
        bad_reads = good[1][1][:at] + ("A" if good[1][1][at] != "A" else "B") + good[1][1][at + 1:]
        cases = {
            "changed": ((GEMMA, bad_line), "digest"),
            "changed reads": ((GEMMA, bad_reads), "the review's reads"),
            "cut short": ((GEMMA, good[1][1][: len(good[1][1]) // 2]), "not JSON"),
            "missing": ((GEMMA, "I could not reach it."), "no review"),
            "another cluster's": ((GEMMA, good[0][1]), "another cluster"),
            "two reviews": ((GEMMA, good[1][1] + good[1][1]), "2 reviews"),
        }
        for name, (pair, reason) in cases.items():
            with self.subTest(case=name):
                merged = self.merged_with([good[0], pair])
                self.assert_held(merged, GEMMA, reason)
                self.assertIn(SEEDED, [r["cluster"] for r in merged["reviews"]])

    def test_select_clusters_takes_each_clusters_settle_floor_and_window_from_its_clock(self):
        # The merge hands select_clusters each cluster's (now, since) from its
        # child's record; a cluster without one keeps the run's own.
        child_now = NOW - timedelta(minutes=5)
        child_since = ur.parse_since(None, child_now)
        end = child_now - ur.AFTER_UPGRADE_SETTLE + timedelta(seconds=30)
        ops = [{**self.gap_operation(GEMMA, end), "project": PROJECT}]
        clusters = [cluster_doc("seeded-a"), cluster_doc("gemma-gpu-upgraded")]
        run_since = ur.parse_since(None, NOW)
        selected, _, upgrading = ur.select_clusters(clusters, ur.empty_ledger(), ops, since=run_since, forced=set(), now=NOW, clocks={GEMMA: (child_now, child_since)})
        # Settling on the child's clock, though settled on the run's.
        self.assertEqual([u["cluster"] for u in upgrading], [GEMMA])
        self.assertTrue(upgrading[0]["settling"])
        # A cluster with no clock keeps the run's window.
        self.assertEqual({s.key: s.window_start for s in selected}, {SEEDED: run_since})
        selected, _, _ = ur.select_clusters(clusters, ur.empty_ledger(), [], since=run_since, forced=set(), now=NOW, clocks={GEMMA: (child_now, child_since)})
        self.assertEqual({s.key: s.window_start for s in selected}, {SEEDED: run_since, GEMMA: child_since})

    def test_the_merge_hands_select_clusters_each_childs_second_and_its_since(self):
        # No report line shows a cluster's `since` today (a new cluster is
        # first seen either way, and its operations come from its record), so
        # the window is pinned where the merge hands it over.
        results = self.results(FakeFleet, NOW)
        with mock.patch.object(ur, "select_clusters", wraps=ur.select_clusters) as spy:
            ur.merge_reviews(args(dry_run=True), results, now=NOW + timedelta(minutes=5))
        self.assertEqual(spy.call_args.kwargs["clocks"], {t: (NOW, ur.parse_since(None, NOW)) for t in (SEEDED, GEMMA)})

    def test_a_child_reviews_on_the_whole_second_it_records(self):
        # The record's clock has whole seconds; the child selects on that same
        # second, so its review (or its hold) is what the merge selects on.
        ledger, guards = self.state()
        text = ur.seal_slice(ur.state_slice(GEMMA, ledger, guards, ur.run_flags(args())))
        # Settling on the recorded second, settled 0.6 s later.
        operations = OPERATIONS + [self.gap_operation(GEMMA, NOW - ur.AFTER_UPGRADE_SETTLE + timedelta(milliseconds=300))]
        body = ur.cluster_review(GEMMA, text, run=FakeFleet(operations=operations), now=NOW + timedelta(milliseconds=600), session_factory=FakeSession)
        self.assertEqual(body["clock"], ur.fmt_ts(NOW))
        self.assertIsNone(body["calls"].get("review"), "the child held the cluster on its recorded second")

    def test_a_record_whose_clock_is_not_this_runs_is_its_clusters_gap(self):
        # The merge selects a cluster on its record's clock, so a clock that
        # isn't a time, runs ahead of the parent's, or predates any child
        # this run could have delegated is refused, not selected on.
        good = self.results(FakeFleet, NOW)
        ledger, guards = self.state()
        text = ur.seal_slice(ur.state_slice(GEMMA, ledger, guards, ur.run_flags(args())))
        unreadable = ur.cluster_review(GEMMA, text, run=FakeFleet(), now=NOW, session_factory=FakeSession)
        unreadable["clock"] = "yesterday"
        ahead = self.results(FakeFleet, NOW + ur.CHILD_CLOCK_AHEAD_TOLERANCE + timedelta(seconds=1), targets=(GEMMA,))[0]
        cases = {
            "unreadable": ((GEMMA, "the child said:\n" + ur.seal_review(unreadable) + "\n"), NOW, ur.CHILD_CLOCK_UNREADABLE_TEXT),
            "ahead": (ahead, NOW, "is ahead of the parent's"),
            "stale": (good[1], NOW + ur.CHILD_CLOCK_MAX_AGE + timedelta(seconds=1), "older than this run could have delegated it"),
        }
        for name, (pair, now, reason) in cases.items():
            with self.subTest(case=name):
                merged = self.merged_with([good[0], pair] if name != "stale" else good, now=now)
                self.assert_held(merged, GEMMA, reason)
                if name != "stale":
                    self.assertIn(SEEDED, [r["cluster"] for r in merged["reviews"]])
        # At the bounds, a record is used.
        for now in (NOW + ur.CHILD_CLOCK_MAX_AGE, NOW - ur.CHILD_CLOCK_AHEAD_TOLERANCE):
            with self.subTest(at=now):
                self.assertEqual(self.merged_with(good, now=now)["refused_reviews"], {})

    def test_a_record_over_another_slice_is_refused(self):
        stale = self.results(FakeFleet, NOW)
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        merged = self.merged_with(stale, now=NOW + timedelta(days=7))
        self.assert_held(merged, SEEDED, "another state slice")

    def test_a_held_cluster_keeps_its_ledger_entry_and_guards(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        ledger, guards = self.state()
        later = NOW + timedelta(days=7)
        good = self.results(FakeFleet, later)
        with mock.patch.dict(os.environ, {}):
            merged = ur.merge_reviews(args(), [good[0], (GEMMA, "no record")], now=later)
        self.assertIn(GEMMA, merged["refused_reviews"])
        after, after_guards = self.state()
        self.assertEqual(after["clusters"][GEMMA], ledger["clusters"][GEMMA])
        self.assertEqual([g for g in after_guards["guards"] if g["cluster"] == GEMMA], [g for g in guards["guards"] if g["cluster"] == GEMMA])

    def test_a_review_whose_json_is_over_the_cap_fits_encoded_and_round_trips(self):
        # A live lane cluster's reads came to 66 KB as JSON (12-05); the
        # listing's node pools and the review repeat their keys.
        pools = [{"name": f"nap-{i}", "config": {"machineType": "e2-standard-4", "diskSizeGb": 100, "imageType": "COS_CONTAINERD",
                  "oauthScopes": ["https://www.googleapis.com/auth/cloud-platform"], "shieldedInstanceConfig": {"enableIntegrityMonitoring": True}},
                  "version": "1.33.5-gke.1000", "status": "RUNNING", "autoscaling": {"enabled": True, "autoprovisioned": True}} for i in range(200)]
        calls = {"review": {"cluster": SEEDED, "pools": pools}}
        self.assertGreater(len(json.dumps(calls)), ur.CLUSTER_REVIEW_MAX_BYTES)
        body = {"kind": ur.CLUSTER_REVIEW_KIND, "version": ur.CLUSTER_REVIEW_VERSION, "checks_revision": ur.CHECKS_REVISION, "target": SEEDED, "slice_digest": "x", "clock": ur.fmt_ts(NOW), "calls": calls, "error": None}
        line = ur.seal_review(body)
        self.assertLess(len(line.encode()), ur.CLUSTER_REVIEW_MAX_BYTES)
        sealed = json.loads(line[len(ur.CLUSTER_REVIEW_PREFIX):])
        self.assertIsNone(sealed["error"])
        self.assertEqual(ur._decode_calls(sealed["calls"]), calls)

    def test_a_record_from_another_record_version_is_named_as_that(self):
        # A release's record carries that release's keys: version 2 had no
        # clock. During a rollout the reason must name the version, not
        # read as a record someone tampered with.
        body = {"kind": ur.CLUSTER_REVIEW_KIND, "version": ur.CLUSTER_REVIEW_VERSION, "checks_revision": ur.CHECKS_REVISION, "target": SEEDED, "slice_digest": "x", "clock": ur.fmt_ts(NOW), "calls": {"review": {}}, "error": None}
        older = {k: v for k, v in body.items() if k != "clock"} | {"version": ur.CLUSTER_REVIEW_VERSION - 1}
        newer = body | {"version": ur.CLUSTER_REVIEW_VERSION + 1, "added": 1}
        for name, record in (("older", older), ("newer", newer)):
            with self.subTest(record=name):
                _, reason = ur.parse_review(ur.seal_review(record), SEEDED, "x", now=NOW)
                self.assertEqual(reason, f"the review is not a version-{ur.CLUSTER_REVIEW_VERSION} cluster review")

    def test_reads_that_dont_decode_are_refused_not_read(self):
        def encoded(raw: bytes) -> str:
            return base64.b64encode(raw).decode()

        whole = zlib.compress(b'{"review":{}}')
        cases = {
            "not a string": {"review": {}},
            "not base64": "!!not base64!!",
            "base64 of nothing compressed": encoded(b"plain text"),
            "a cut-short stream": encoded(whole[: len(whole) // 2]),
            "data after the stream": encoded(whole + b"tail"),
            "past the decompressed cap": encoded(zlib.compress(b"0" * (ur.REVIEW_CALLS_DECODED_MAX_BYTES + 10))),
            "not JSON": encoded(zlib.compress(b"{not json")),
            "nested past the interpreter": encoded(zlib.compress(b"[" * 200000 + b"]" * 200000)),
            "nested past the depth cap": encoded(zlib.compress(b'{"a":' * (ur.REVIEW_CALLS_MAX_DEPTH + 1) + b"1" + b"}" * (ur.REVIEW_CALLS_MAX_DEPTH + 1))),
        }
        for name, value in cases.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                ur._decode_calls(value)
        # Through parse_review: a record around a small zlib bomb (a few KB
        # that inflate past the cap) is refused with the reason, never
        # truncated and merged.
        bomb = cases["past the decompressed cap"]
        self.assertLess(len(bomb), 4096)
        body = {"kind": ur.CLUSTER_REVIEW_KIND, "version": ur.CLUSTER_REVIEW_VERSION, "checks_revision": ur.CHECKS_REVISION, "target": SEEDED, "slice_digest": "x", "clock": ur.fmt_ts(NOW), "calls": bomb, "error": None, "digest": "0" * 64}
        parsed, reason = ur.parse_review(ur.CLUSTER_REVIEW_PREFIX + ur._canonical(body), SEEDED, "x")
        self.assertIsNone(parsed)
        self.assertIn("past the cap", reason)

    def test_a_resealed_record_from_another_collector_revision_is_refused(self):
        # A mixed rollout: the child's image runs another collector revision,
        # and its record is sealed whole, so only the revision check stands
        # between it and the merge. It is held with that reason; the sibling
        # still merges.
        ledger, guards = self.state()
        text = ur.seal_slice(ur.state_slice(GEMMA, ledger, guards, ur.run_flags(args())))
        body = ur.cluster_review(GEMMA, text, run=FakeFleet(), now=NOW, session_factory=FakeSession)
        other = "f" * 64 if ur.CHECKS_REVISION != "f" * 64 else "e" * 64
        resealed = "the child said:\n" + ur.seal_review({**body, "checks_revision": other}) + "\n"
        parsed, reason = ur.parse_review(resealed, GEMMA, self.slice_for(GEMMA))
        self.assertIsNone(parsed)
        self.assertIn("collector revision", reason)
        good = self.results(FakeFleet, NOW, targets=(SEEDED,))
        merged = self.merged_with([good[0], (GEMMA, resealed)])
        self.assert_held(merged, GEMMA, "collector revision")
        self.assertIn(SEEDED, [r["cluster"] for r in merged["reviews"]])

    def test_a_refused_record_for_a_cluster_new_to_the_ledger_has_its_own_manifest_entry(self):
        # A first run: no ledger cluster, so no listing line names GEMMA, and
        # its sibling's accepted record already carries the project. The
        # manifest still holds GEMMA, with the refusal as its error, so
        # `finish` requires it in the document's scope.
        self.assertFalse(self.state()[0].get("clusters"))
        good = self.results(FakeFleet, NOW)
        manifest_path = self.home / "m.json"
        merged = ur.merge_reviews(args(manifest_file=str(manifest_path), output=str(self.home / "out.json"), report=str(self.home / "r.md")), [good[0], (GEMMA, "I could not reach it.")], now=NOW)
        self.assertIn(GEMMA, merged["refused_reviews"])
        entries = {e["name"]: e for e in merged["manifest"]["clusters"]}
        self.assertIn(SEEDED, entries)
        self.assertIn(GEMMA, entries)
        self.assertEqual(entries[GEMMA]["outcome"], ur.MANIFEST_OUTCOME_GATE_FAILED)
        self.assertIn("the child's review was not used", entries[GEMMA]["error"])
        self.assertIn("no review", entries[GEMMA]["error"])

    def test_a_record_nested_deep_is_refused_not_a_crash(self):
        # Deep enough that re-encoding it for the digest would overflow the
        # interpreter, small enough to pass the size caps.
        deep = b"[" * 20000 + b"]" * 20000
        calls = base64.b64encode(zlib.compress(deep, 9)).decode()
        body = {"kind": ur.CLUSTER_REVIEW_KIND, "version": ur.CLUSTER_REVIEW_VERSION, "checks_revision": ur.CHECKS_REVISION, "target": SEEDED, "slice_digest": "x", "clock": ur.fmt_ts(NOW), "calls": calls, "error": None, "digest": "0" * 64}
        parsed, reason = ur.parse_review(ur.CLUSTER_REVIEW_PREFIX + ur._canonical(body), SEEDED, "x")
        self.assertIsNone(parsed)
        self.assertIn("nest deeper", reason)
        # Its peers still merge.
        good = self.results(FakeFleet, NOW, targets=(SEEDED,))
        merged = self.merged_with([good[0], (GEMMA, "the child said:\n" + ur.CLUSTER_REVIEW_PREFIX + ur._canonical({**body, "target": GEMMA}) + "\n")])
        self.assertIn(GEMMA, merged["refused_reviews"])
        self.assertIn(SEEDED, [r["cluster"] for r in merged["reviews"]])

    def test_the_decode_cap_is_the_parents_own_state_cap(self):
        import report_status  # noqa: PLC0415
        self.assertLessEqual(ur.REVIEW_CALLS_DECODED_MAX_BYTES, report_status.STATE_MAX_BYTES)

    def test_the_digest_covers_the_decoded_reads(self):
        good = self.results(FakeFleet, NOW)
        line = next(l for l in good[1][1].splitlines() if l.startswith(ur.CLUSTER_REVIEW_PREFIX))
        sealed = json.loads(line[len(ur.CLUSTER_REVIEW_PREFIX):])
        calls = ur._decode_calls(sealed["calls"])
        # The same reads compressed another way keep the seal.
        recompressed = {**sealed, "calls": base64.b64encode(zlib.compress(ur._canonical(calls).encode(), 1)).decode()}
        self.assertNotEqual(recompressed["calls"], sealed["calls"])
        parsed, reason = ur.parse_review(ur.CLUSTER_REVIEW_PREFIX + ur._canonical(recompressed), GEMMA, self.slice_for(GEMMA))
        self.assertEqual(reason, "")
        self.assertEqual(parsed["calls"], calls)
        # Other reads under the same digest are refused.
        changed = copy.deepcopy(calls)
        changed["enumerate"][0][0]["status"] = "STOPPING"
        swapped = {**sealed, "calls": ur._encode_calls(changed)}
        parsed, reason = ur.parse_review(ur.CLUSTER_REVIEW_PREFIX + ur._canonical(swapped), GEMMA, self.slice_for(GEMMA))
        self.assertIsNone(parsed)
        self.assertIn("digest", reason)

    def test_an_oversized_review_is_replaced_by_one_naming_the_cap(self):
        # Hex doesn't compress below half its length, so this is over the cap encoded.
        pad = secrets.token_hex(ur.CLUSTER_REVIEW_MAX_BYTES)
        body = {"kind": ur.CLUSTER_REVIEW_KIND, "version": ur.CLUSTER_REVIEW_VERSION, "checks_revision": ur.CHECKS_REVISION, "target": SEEDED, "slice_digest": "x", "clock": ur.fmt_ts(NOW), "calls": {"review": {"cluster": SEEDED, "pad": pad}}, "error": None}
        line = ur.seal_review(body)
        self.assertLess(len(line.encode()), ur.CLUSTER_REVIEW_MAX_BYTES)
        parsed, reason = ur.parse_review(line, SEEDED, "x")
        self.assertIsNone(parsed)
        self.assertIn("over the", reason)

    def test_a_review_over_the_cap_for_its_log_volume_rows_keeps_the_review(self):
        # A cluster with many logging containers: the gate's log-volume table
        # alone puts the record over the cap. The child cuts the table to its
        # breach rows and the first CLUSTER_REVIEW_OTHER_ROWS_MAX others, and
        # the parent has the cluster's review. Without the cut the record
        # carries only the error and the parent holds the cluster.
        flags = ur.run_flags(args())

        def child(pairs, now, target=SEEDED):
            ledger, guards = self.state()
            text = ur.seal_slice(ur.state_slice(target, ledger, guards, flags))
            return ur.cluster_review(target, text, run=FakeFleet(), now=now, session_factory=lambda: FakeSession(extra_after=pairs))

        def made_up(count, byte_count):
            # Names that do not repeat a prefix, so the rows compress as real names do.
            return {(f"ns-{i * 2654435761 % 2**32:08x}", f"ctr-{i * 40503 % 2**32:08x}"): byte_count + i for i in range(count)}

        def merged(line, now):
            other = ur.seal_review(child({}, now, target=GEMMA))
            result = self.merged_with([(SEEDED, line), (GEMMA, other)], now=now)
            self.assertEqual(result["refused_reviews"], {})
            return result

        def assert_cut(whole, gate, breaches):
            # `whole` is the gate with the table the child read; `gate` is what the parent has.
            rows, kept = whole["log_volume"]["rows"], gate["log_volume"]["rows"]
            self.assertEqual(sum(1 for r in rows if r["breach"]), breaches, "the table must have these breach rows for this to mean anything")
            # Each breach row, wherever it is in the table, then the first others in the table's order.
            self.assertEqual([r for r in kept if r["breach"]], [r for r in rows if r["breach"]])
            self.assertEqual([r for r in kept if not r["breach"]], [r for r in rows if not r["breach"]][: ur.CLUSTER_REVIEW_OTHER_ROWS_MAX])
            self.assertEqual(gate["log_volume"][ur.LOG_VOLUME_ROWS_NOT_KEPT_KEY], len(rows) - len(kept))
            # What the gate and the Markdown report read is what the whole table gave.
            self.assertEqual((gate["verdict"], gate["reasons"]), (whole["verdict"], whole["reasons"]))
            self.assertEqual(ur._gate_lines(gate), ur._gate_lines(whole))

        def over_the_cap(body):
            self.assertGreater(len(ur._sealed_line(body).encode()), ur.CLUSTER_REVIEW_MAX_BYTES, "the whole record must be over the cap for this to mean anything")
            line = ur.seal_review(body)
            self.assertLess(len(line.encode()), ur.CLUSTER_REVIEW_MAX_BYTES)
            return line

        quiet = made_up(3000, 1000)
        # Each of these containers is new and has 2 GiB in the complete week after: a breach row.
        loud = {(f"loud-{i}", "c"): (2 << 30) + i for i in range(40)}
        week_later = NOW + timedelta(days=7)
        with self.subTest("a reviewed cluster, no breach row"):
            body = child(quiet, NOW)
            review = next(r for r in merged(over_the_cap(body), NOW)["reviews"] if r["cluster"] == SEEDED)
            assert_cut(body["calls"]["review"]["gate"], review["gate"], 0)
        with self.subTest("a reviewed cluster, breach rows first in the table"):
            body = child({**quiet, **loud}, week_later)
            review = next(r for r in merged(over_the_cap(body), week_later)["reviews"] if r["cluster"] == SEEDED)
            assert_cut(body["calls"]["review"]["gate"], review["gate"], len(loud))
        with self.subTest("a reviewed cluster, breach rows behind every other row"):
            # A container that logs much more, with a ratio under the threshold, has a larger
            # rise than a breach row and no breach: a breach row can be anywhere in the table.
            body = child({**quiet, **loud}, week_later)
            table = body["calls"]["review"]["gate"]["log_volume"]
            table["rows"] = [r for r in table["rows"] if not r["breach"]] + [r for r in table["rows"] if r["breach"]]
            self.assertFalse(any(r["breach"] for r in table["rows"][: ur.CLUSTER_REVIEW_OTHER_ROWS_MAX + 1]))
            review = next(r for r in merged(over_the_cap(body), week_later)["reviews"] if r["cluster"] == SEEDED)
            assert_cut(body["calls"]["review"]["gate"], review["gate"], len(loud))
        with self.subTest("a record under the cap is not changed"):
            body = child(made_up(300, 1000), NOW)
            line = ur.seal_review(body)
            self.assertEqual(line, ur._sealed_line(body))
            review = next(r for r in merged(line, NOW)["reviews"] if r["cluster"] == SEEDED)
            self.assertNotIn(ur.LOG_VOLUME_ROWS_NOT_KEPT_KEY, review["gate"]["log_volume"])
        with self.subTest("an unchanged cluster, the table of its re-read gate"):
            # The cluster was reviewed in the week of its upgrade, and its ledger gate is
            # pending: the next full run reads the log volume again, and that table is the
            # one over the cap.
            ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
            ledger_path = self.home / ur.LEDGER_FILENAME
            ledger = ur.load_json(ledger_path, {})
            ledger["clusters"][SEEDED][ur.LEDGER_GATE_KEY].update(verdict=ur.GATE_PENDING, reasons=[ur.GATE_REASON_AFTER_WEEK.format(at="x")], after_complete=False)
            ur.write_json_atomically(ledger_path, ledger)
            body = child({**quiet, **loud}, LATER)
            self.assertNotIn("review", body["calls"])
            result = merged(over_the_cap(body), LATER)
            unchanged = next(u for u in result["unchanged"] if u["cluster"] == SEEDED)
            assert_cut(body["calls"]["reread_gate"]["gate"], unchanged["gate"], len(loud))
            warnings = [w for w in result["sections"]["warnings"] if w["kind"] == ur.INCIDENT_LOG_VOLUME and w["cluster"] == SEEDED]
            self.assertEqual(len(warnings), len(loud))

    def test_a_slice_for_another_cluster_or_with_another_clusters_state_is_refused(self):
        ledger, guards = ur.empty_ledger(), ur.empty_guards()
        flags = ur.run_flags(args())
        other = ur.seal_slice(ur.state_slice(GEMMA, ledger, guards, flags))
        body = ur.cluster_review(SEEDED, other, run=FakeFleet(), now=NOW)
        self.assertIn("not " + SEEDED, body["error"])
        widened = ur.state_slice(SEEDED, ledger, guards, flags)
        widened["guards"]["guards"] = [{"cluster": GEMMA, "id": "g"}]
        body = ur.cluster_review(SEEDED, ur.seal_slice(widened), run=FakeFleet(), now=NOW)
        self.assertIn("another cluster", body["error"])

    def test_a_wrongly_typed_slice_is_refused_not_raised(self):
        # #9330: valid JSON with the slice's keys but the wrong types is a
        # refused slice (a ValueError the child records), never a traceback.
        flags = ur.run_flags(args())

        def sealed(**over):
            state = ur.state_slice(SEEDED, ur.empty_ledger(), ur.empty_guards(), flags)
            state.update(over)
            return ur.seal_slice(state)

        shapes = {
            "a truthy non-dict ledger": sealed(ledger=["x"]),
            "a truthy non-dict guards": sealed(guards="x"),
            "a non-list guards.guards": sealed(guards={"guards": 5}),
            "a non-dict guard entry": sealed(guards={"guards": ["x"]}),
            "a null ledger": sealed(ledger=None),
            "a null guards": sealed(guards=None),
            "an empty-list guards": sealed(guards=[]),
            "guards without its list": sealed(guards={}),
            "a slice nested past the parser's depth": ur.STATE_SLICE_PREFIX + "[" * 100000 + "]" * 100000,
        }
        for name, text in shapes.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    ur.parse_slice(text, SEEDED)
                body = ur.cluster_review(SEEDED, text, run=FakeFleet(), now=NOW)
                self.assertTrue(body["error"].startswith("the slice was refused: "), body["error"])
        # A slice json.loads reads but json.dumps can't re-encode (a depth
        # window on Python 3.11) is refused too, since the child digests it.
        text = sealed()
        with mock.patch.object(ur, "_canonical", side_effect=RecursionError):
            with self.assertRaises(ValueError):
                ur.parse_slice(text, SEEDED)
            body = ur.cluster_review(SEEDED, text, run=FakeFleet(), now=NOW)
        self.assertTrue(body["error"].startswith("the slice was refused: "), body["error"])

    def test_the_parent_runs_no_command(self):
        results = self.results(FakeFleet, NOW)

        def no_commands(argv, **_k):
            raise AssertionError(f"the parent ran {argv}")

        with mock.patch.object(ur, "default_run", no_commands):
            merged = self.merged_with(results)
        self.assertEqual(merged["refused_reviews"], {})

    def test_the_cli_round_trips_slices_reviews_and_the_merge(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(ur, "broker_state", return_value=None):
            self.assertEqual(ur.main(["--scope-projects", PROJECT, "--full", "--slices", SEEDED, GEMMA]), 0)
        lines = out.getvalue().splitlines()
        # The parent's next step comes last, after every slice line (#8843).
        self.assertEqual(lines[-1], ur.SLICES_NEXT_STEP_FORMAT.format(count=2))
        slices = dict(line.split(" ", 1) for line in lines[:-1])
        self.assertEqual(sorted(slices), sorted([SEEDED, GEMMA]))
        pairs = []
        for target in (SEEDED, GEMMA):
            slice_path = self.home / f"slice-{target.replace('/', '_')}"
            slice_path.write_text("the parent's slice:\n" + slices[target] + "\n")
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "default_monitoring_session", FakeSession):
                self.assertEqual(ur.main(["--scope-projects", PROJECT, "--cluster-review", target, "--slice-file", str(slice_path)]), 0)
            result_path = self.home / f"result-{target.replace('/', '_')}"
            result_path.write_text(out.getvalue())
            pairs.append(f"{target}={result_path}")
        out = io.StringIO()

        def no_commands(argv, **_k):
            raise AssertionError(f"the parent ran {argv}")

        with redirect_stdout(out), mock.patch.object(ur, "default_run", no_commands), mock.patch.object(ur, "broker_state", return_value=None):
            self.assertEqual(ur.main(["--scope-projects", PROJECT, "--full", "--dry-run", "--merge-reviews", *pairs]), 0)
        self.assertIn("unchanged", out.getvalue().lower())

    def test_the_cli_refuses_a_malformed_pair_or_a_stray_slice_file(self):
        for argv in (["--merge-reviews", "results.txt"], ["--merge-reviews", f"{SEEDED}="], ["--slice-file", "x"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                self.assertEqual(ur.main(["--scope-projects", PROJECT, *argv]), ur.EXIT_USAGE)

    def _resealed(self, text, mutate):
        line = next(l for l in text.splitlines() if l.startswith(ur.CLUSTER_REVIEW_PREFIX))
        body = json.loads(line[len(ur.CLUSTER_REVIEW_PREFIX):])
        body.pop("digest")
        body["calls"] = ur._decode_calls(body["calls"])
        mutate(body["calls"])
        return ur.seal_review(body)

    def test_a_record_cannot_reach_another_clusters_state(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        later = NOW + timedelta(days=7)
        _, guards = self.state()
        gemma_guard = next(g["id"] for g in guards["guards"] if g["cluster"] == GEMMA)

        def clear_a_peers_guard(calls):
            calls["recheck"]["cleared"] = list(calls["recheck"]["cleared"]) + [gemma_guard]

        def other_server_config(calls):
            calls["server_config"][0]["defaultClusterVersion"] = "9.9.9-gke.1"

        good = self.results(FakeFleet, later)
        merged = self.merged_with([(SEEDED, self._resealed(good[0][1], clear_a_peers_guard)), good[1]], now=later)
        self.assert_held(merged, SEEDED, "outside its cluster")
        self.assertIn(gemma_guard, [g["id"] for g in merged["guards"]])
        merged = self.merged_with([(SEEDED, self._resealed(good[0][1], other_server_config)), good[1]], now=later)
        self.assertTrue(any("disagree on its server config" in line for line in merged["failed_reads"]), merged["failed_reads"])
        self.assertNotIn("9.9.9", json.dumps(merged["unchanged"]))

        def guard_with_a_peers_id(calls):
            calls["recheck"]["refreshed"] = [gemma_guard]

        def guards_not_a_list(calls):
            calls["recheck"]["cleared"] = {"x": 1}

        for mutate, reason in ((guard_with_a_peers_id, "outside its cluster"), (guards_not_a_list, "not lists of guard ids")):
            merged = self.merged_with([(SEEDED, self._resealed(good[0][1], mutate)), good[1]], now=later)
            self.assert_held(merged, SEEDED, reason)

    def test_a_resealed_record_of_the_wrong_shape_is_held_never_a_crash(self):
        # A child that recomputes the digest can send any shape. Each one
        # below broke the merge for every cluster before it was checked: now
        # it holds its own cluster and its peer merges.
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        later = NOW + timedelta(days=7)
        good = self.results(FakeFleet, later)

        def setter(part, value):
            def mutate(calls):
                calls[part] = value
            return mutate

        def op_field(calls):
            calls["operations"] = [[{"name": "op-1", "targetLink": 5}], None]

        shapes = {
            "enumerate not a pair": setter("enumerate", 5),
            "enumerate one element": setter("enumerate", [[{"project": PROJECT}]]),
            "operations an object": setter("operations", {"a": 1}),
            "operations three elements": setter("operations", [[], None, 1]),
            "operation link a number": op_field,
            "enumerate error a number": setter("enumerate", [[], 5]),
            "server config a number": setter("server_config", 5),
        }
        for name, mutate in shapes.items():
            with self.subTest(shape=name):
                merged = self.merged_with([(SEEDED, self._resealed(good[0][1], mutate)), good[1]], now=later)
                self.assertIn(SEEDED, merged["refused_reviews"])
                self.assertNotIn(GEMMA, merged["refused_reviews"])

    def test_records_that_still_break_the_merge_hold_every_cluster_and_the_manifest_prints(self):
        # Records that pass every check but still raise inside the run (a
        # shape no check foresaw): the safety net runs it again with every
        # record refused. The first run is made to raise here.
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        later = NOW + timedelta(days=7)
        good = self.results(FakeFleet, later)
        real, calls = ur.collect_fleet, []

        def first_raises(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise KeyError("project")
            return real(*a, **k)

        with mock.patch.object(ur, "collect_fleet", side_effect=first_raises):
            merged = self.merged_with(good, now=later)
        self.assertEqual(len(calls), 2)
        for cluster in (SEEDED, GEMMA):
            self.assertIn("the merge could not use the children's reviews", merged["refused_reviews"].get(cluster, ""))
        self.assertIn("report", merged)

    def test_the_safety_net_never_reruns_a_state_error_or_a_run_that_began_writing(self):
        # Neither is the children's records: a second run would replace the
        # real cause with the crash record the first one set aside, or write
        # the store's state again after it was saved.
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        later = NOW + timedelta(days=7)
        good = self.results(FakeFleet, later)
        real = ur.collect_fleet
        raises = {
            "a state error": lambda *a, **k: (_ for _ in ()).throw(ur.StateUnreadable("the real cause")),
            "a store path it may not use": lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")),
            "after a write began": lambda *a, **k: (k["on_write"](), (_ for _ in ()).throw(KeyError("project")))[1],
        }
        for name, first in raises.items():
            calls = []

            def counted(*a, first=first, **k):
                calls.append(1)
                return first(*a, **k) if len(calls) == 1 else real(*a, **k)

            with self.subTest(case=name), mock.patch.object(ur, "collect_fleet", side_effect=counted):
                with self.assertRaises((ur.StateUnreadable, PermissionError, KeyError)) as caught:
                    ur.merge_reviews(args(), good, now=later)
                self.assertEqual(len(calls), 1)
                if name == "a state error":
                    self.assertEqual(str(caught.exception), "the real cause")

    def test_the_write_hook_fires_before_the_first_write_and_never_on_a_dry_run(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        later = NOW + timedelta(days=7)
        good = self.results(FakeFleet, later)
        for dry_run in (True, False):
            told = []
            real = ur.collect_fleet

            def watched(*a, **k):
                inner = k["on_write"]

                def hook():
                    told.append((ur.LEDGER_FILENAME, json.loads((self.home / ur.LEDGER_FILENAME).read_text())["clusters"]))
                    inner()
                k["on_write"] = hook
                return real(*a, **k)

            before = json.loads((self.home / ur.LEDGER_FILENAME).read_text())["clusters"]
            with self.subTest(dry_run=dry_run), mock.patch.object(ur, "collect_fleet", side_effect=watched):
                ur.merge_reviews(args(dry_run=dry_run), good, now=later)
                self.assertEqual(len(told), 0 if dry_run else 1)
                if told:
                    self.assertEqual(told[0][1], before)

    def test_slices_refuse_the_states_the_collector_refuses(self):
        ur.collect(args(), run=FakeFleet(), now=NOW, session=FakeSession())
        ledger, guards = self.home / ur.LEDGER_FILENAME, self.home / ur.GUARDS_FILENAME

        def slices():
            err = io.StringIO()
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(err), mock.patch.object(ur, "broker_state", return_value=None):
                code = ur.main(["--scope-projects", PROJECT, "--full", "--slices", SEEDED])
            return code, out.getvalue(), err.getvalue()

        saved = guards.read_bytes()
        guards.unlink()
        code, out, err = slices()
        self.assertEqual((code, out), (ur.EXIT_USAGE, ""))
        self.assertIn("is absent beside a live", err)
        guards.write_bytes(saved)
        # A ledger set aside by an earlier run: with guards beside no
        # ledger, only the crash-record check stands between the slices
        # and an empty baseline.
        crash = self.home / (ur.LEDGER_FILENAME + ".unreadable-20261208T000000Z")
        ledger.rename(crash)
        code, out, err = slices()
        self.assertEqual((code, out), (ur.EXIT_USAGE, ""))
        self.assertIn("a crash record", err)
        crash.rename(ledger)
        self.assertEqual(slices()[0], 0)
        link = self.home.parent / (self.home.name + "-link")
        link.symlink_to(self.home)
        try:
            with mock.patch.object(ur, "data_dir", return_value=link):
                code, out, err = slices()
        finally:
            link.unlink()
        self.assertEqual((code, out), (ur.EXIT_USAGE, ""))
        self.assertIn("is a symbolic link", err)

    def test_a_result_nested_past_the_interpreter_is_refused_not_a_crash(self):
        # Under the line cap, and deep enough that json.loads raises
        # RecursionError on the interpreters the worker image may carry.
        deep = ur.CLUSTER_REVIEW_PREFIX + "[" * 30000 + "]" * 30000
        parsed, reason = ur.parse_review(deep, SEEDED, "x")
        self.assertIsNone(parsed)
        self.assertTrue(reason)
        with mock.patch.object(ur.json, "loads", side_effect=RecursionError):
            parsed, reason = ur.parse_review(ur.CLUSTER_REVIEW_PREFIX + "{}", SEEDED, "x")
        self.assertIsNone(parsed)
        self.assertIn("not JSON", reason)

    def test_an_operation_guard_is_answered_by_its_own_clusters_operation_alone(self):
        guard = {"id": f"{SEEDED}#failure#op#operation/op-1", "cluster": SEEDED, "entry": ur.ENTRY_OPERATION, "object": "operation/op-1"}
        peer_op = {"project": PROJECT, "name": "op-1", "operationType": "UPGRADE_MASTER", "status": "DONE", "targetLink": f"https://container.googleapis.com/v1/projects/{PROJECT}/locations/{LOCATION}/clusters/gemma-gpu-upgraded", "startTime": "2026-10-08T00:00:00Z", "endTime": "2026-10-08T01:00:00Z"}
        out = ur.recheck_operation_guards([guard], [peer_op], {PROJECT}, set(), "2026-10-09T00:00:00Z")
        self.assertNotIn(guard["id"], [c["id"] for c in out["cleared"]])
        self.assertIn(guard["id"], [c["id"] for c in out["unlisted"]])


class TaskFilesTest(unittest.TestCase):
    """Task files (#8843, #9058): on a worker that names its delegate task
    directory, --slices writes each child's whole task text,
    carrying its slice, goes to a private file in the worker's delegate task
    directory, and the parent's delegate call names the file (text_file)
    instead of carrying the slice. The text is the inline task's, byte for
    byte; the call shrinks to a path per cluster; a refusal writes no file and
    prints no line to delegate from."""

    # A delegate call's entry for one cluster, as the NEXT STEP line asks for
    # it, must stay under this: the point is that the call carries no slice.
    ENTRY_MAX_BYTES = 512

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.task_dir = self.home / "scratch" / "delegate-tasks"
        (self.home / "scratch").mkdir(mode=0o700)
        self.env = mock.patch.dict(os.environ, {ur.HERMES_HOME_ENV: self.tmp.name, ur.STORE_HOME_ENV: self.tmp.name, ur.DELEGATE_TASK_DIR_ENV: str(self.task_dir)})
        self.env.start()
        self.err = io.StringIO()
        self.err_cm = redirect_stderr(self.err)
        self.err_cm.__enter__()
        self.state_mock = mock.patch.object(ur, "broker_state", return_value=None)
        self.state_mock.start()

    def tearDown(self):
        self.state_mock.stop()
        self.err_cm.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def run_slices(self, *targets, task_files=True):
        """--slices as a worker runs it: with the task directory named, as a
        delegating turn on an adapter that reads text_file is told it, or
        without, as on an older adapter."""
        out = io.StringIO()
        env = {} if task_files else {ur.DELEGATE_TASK_DIR_ENV: ""}
        with redirect_stdout(out), mock.patch.dict(os.environ, env):
            if not task_files:
                del os.environ[ur.DELEGATE_TASK_DIR_ENV]
            code = ur.main(["--scope-projects", PROJECT, "--full", "--slices", *targets])
        return code, out.getvalue().splitlines()

    def saved_runs(self, count):
        for week in range(count):
            ur.collect(args(), run=FakeFleet(), now=NOW + timedelta(days=7 * week), session=FakeSession())

    def files(self):
        return sorted(self.task_dir.iterdir()) if self.task_dir.exists() else []

    def test_each_file_holds_the_inline_task_and_the_lines_name_them(self):
        self.saved_runs(1)
        code, inline = self.run_slices(SEEDED, GEMMA, task_files=False)
        self.assertEqual(code, 0)
        slices = dict(line.split(" ", 1) for line in inline[:-1])
        code, lines = self.run_slices(SEEDED, GEMMA)
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertEqual(lines[-1], ur.TASK_FILES_NEXT_STEP_FORMAT.format(count=2))
        printed = dict(line.split(" ", 1) for line in lines[:-1])
        self.assertEqual(sorted(printed), sorted([SEEDED, GEMMA]))
        for target, path in printed.items():
            with self.subTest(target=target):
                p = Path(path)
                self.assertEqual(p.parent, self.task_dir)
                self.assertRegex(p.name, ur.DELEGATE_TASK_FILE_NAME)
                self.assertEqual(p.read_text(), ur.child_task_text(target, slices[target]))
                st = p.lstat()
                self.assertTrue(stat.S_ISREG(st.st_mode))
                self.assertEqual(st.st_mode & 0o777, 0o400)
                self.assertEqual(st.st_uid, os.geteuid())
        self.assertEqual(self.task_dir.stat().st_mode & 0o777, 0o700)

    def test_a_second_batch_gets_new_files_and_leaves_the_first(self):
        self.saved_runs(1)
        _, first = self.run_slices(SEEDED)
        _, second = self.run_slices(SEEDED)
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(len(self.files()), 2)

    def test_the_child_task_runs_the_review_over_the_slice_and_the_merge_takes_it(self):
        self.saved_runs(1)
        _, lines = self.run_slices(SEEDED, GEMMA)
        pairs = []
        for target, path in (line.split(" ", 1) for line in lines[:-1]):
            text = Path(path).read_text()
            command = text.splitlines()[2]
            self.assertEqual(shlex.split(command.removesuffix(" <<'SLICE'")), ["python3", ur.INSTALLED_COLLECTOR, "--scope-projects", PROJECT, "--cluster-review", target, "--slice-file", "-"])
            # What the heredoc hands the command on stdin: the lines between
            # it and the closing SLICE line.
            body = text.split(command + "\n", 1)[1].split("\nSLICE\n", 1)[0] + "\n"
            out = io.StringIO()
            with redirect_stdout(out), mock.patch.object(sys, "stdin", io.StringIO(body)), mock.patch.object(ur, "default_run", FakeFleet()), mock.patch.object(ur, "default_monitoring_session", FakeSession):
                self.assertEqual(ur.main(["--scope-projects", PROJECT, "--cluster-review", target, "--slice-file", "-"]), 0)
            result = self.home / f"result-{target.replace('/', '_')}"
            result.write_text(out.getvalue())
            pairs.append(f"{target}={result}")

        def no_commands(argv, **_k):
            raise AssertionError(f"the parent ran {argv}")

        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(ur, "default_run", no_commands):
            self.assertEqual(ur.main(["--scope-projects", PROJECT, "--full", "--dry-run", "--merge-reviews", *pairs]), 0)
        self.assertNotIn("not used", out.getvalue())

    def test_after_several_saved_runs_the_call_carries_a_path_not_the_slice(self):
        # Several weekly runs' ledger and guards: the state a slice carries
        # grows with them, and the delegate call must not.
        self.saved_runs(4)
        _, inline = self.run_slices(SEEDED, GEMMA, task_files=False)
        slices = dict(line.split(" ", 1) for line in inline[:-1])
        _, lines = self.run_slices(SEEDED, GEMMA)
        for target, path in (line.split(" ", 1) for line in lines[:-1]):
            project, location, cluster = target.split("/")
            entry = {"addressee": "cluster", "text_file": path, "parameters": {"project": project, "location": location, "cluster": cluster}}
            size = len(json.dumps(entry).encode())
            with self.subTest(target=target):
                self.assertLessEqual(size, self.ENTRY_MAX_BYTES)
                self.assertGreater(len(slices[target].encode()), 4 * size, "the slice must be big enough for this to mean anything")
                self.assertEqual(Path(path).read_text(), ur.child_task_text(target, slices[target]))
                self.assertLessEqual(len(Path(path).read_bytes()), ur.DELEGATE_TEXT_CAP)

    def test_the_longest_task_fits_the_delegation_cap(self):
        # A slice at its cap, for the longest target the names allow, still
        # fits a delegation with the command around it.
        target = f"{'p' * 30}/{'l' * 30}/{'c' * 40}"
        text = ur.child_task_text(target, "x" * ur.STATE_SLICE_MAX_BYTES)
        self.assertLessEqual(len(text.encode()), ur.DELEGATE_TEXT_CAP)

    def test_a_task_over_the_cap_writes_no_file_for_any_cluster(self):
        self.saved_runs(1)
        with mock.patch.object(ur, "DELEGATE_TEXT_CAP", 600):
            code, lines = self.run_slices(SEEDED, GEMMA)
        self.assertEqual(code, ur.EXIT_USAGE)
        self.assertEqual(lines, [])
        self.assertEqual(self.files(), [])
        self.assertIn("over the delegation cap", self.err.getvalue())

    def test_a_symlinked_or_shared_directory_is_refused(self):
        self.saved_runs(1)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        cases = {
            "symlinked directory": lambda: self.task_dir.symlink_to(elsewhere),
            "symlinked parent": lambda: (shutil.rmtree(self.home / "scratch"), (self.home / "scratch").symlink_to(elsewhere)),
            "group-writable directory": lambda: (self.task_dir.mkdir(), self.task_dir.chmod(0o770)),
        }
        for name, make in cases.items():
            with self.subTest(name):
                make()
                code, lines = self.run_slices(SEEDED)
                self.assertEqual(code, ur.EXIT_USAGE)
                self.assertEqual(lines, [])
                self.assertEqual(list(elsewhere.iterdir()), [])
                self.assertIn("can't be used", self.err.getvalue())
                for p in (self.task_dir, self.home / "scratch"):
                    if p.is_symlink():
                        p.unlink()
                    elif p.is_dir() and p == self.task_dir:
                        shutil.rmtree(p)
                (self.home / "scratch").mkdir(mode=0o700, exist_ok=True)

    def test_a_task_directory_name_the_adapter_wouldnt_read_is_refused(self):
        # The adapter reads only a clean path (filepath.Clean, no control
        # character), so a name it would refuse writes no file and prints
        # no line to delegate from, rather than paths every call then fails on.
        self.saved_runs(1)
        for name, value in {
            "leading //": "/" + str(self.task_dir),
            "newline": str(self.task_dir) + "\nx",
            "DEL": str(self.task_dir) + "\x7f",
        }.items():
            with self.subTest(name), mock.patch.dict(os.environ, {ur.DELEGATE_TASK_DIR_ENV: value}):
                code, lines = self.run_slices(SEEDED)
                self.assertEqual(code, ur.EXIT_USAGE)
                self.assertEqual(lines, [])
                self.assertFalse(self.task_dir.exists())
                self.assertIn("can't be used", self.err.getvalue())

    def test_an_existing_name_is_never_replaced_or_followed(self):
        self.saved_runs(1)
        self.task_dir.mkdir(mode=0o700, parents=True)
        target_file = self.home / "victim"
        target_file.write_text("keep")
        name = f"{SEEDED.replace('/', '_')}-00000000.task"
        (self.task_dir / name).symlink_to(target_file)
        with mock.patch.object(ur.os, "urandom", return_value=b"\0\0\0\0"):
            code, lines = self.run_slices(SEEDED)
        self.assertEqual(code, ur.EXIT_USAGE)
        self.assertEqual(lines, [])
        self.assertEqual(target_file.read_text(), "keep")

    def test_a_failure_partway_leaves_no_file(self):
        self.saved_runs(1)
        self.task_dir.mkdir(mode=0o700, parents=True)
        (self.task_dir / f"{GEMMA.replace('/', '_')}-00000000.task").write_text("in the way")
        with mock.patch.object(ur.os, "urandom", return_value=b"\0\0\0\0"):
            code, lines = self.run_slices(SEEDED, GEMMA)
        self.assertEqual(code, ur.EXIT_USAGE)
        self.assertEqual(lines, [])
        self.assertEqual([p.name for p in self.files()], [f"{GEMMA.replace('/', '_')}-00000000.task"])

    def test_a_directory_another_run_made_first_is_used(self):
        self.saved_runs(1)
        real_mkdir = os.mkdir

        def racing_mkdir(name, mode=0o777, *, dir_fd=None):
            real_mkdir(name, 0o700, dir_fd=dir_fd)
            raise FileExistsError(name)

        with mock.patch.object(ur.os, "mkdir", racing_mkdir):
            code, lines = self.run_slices(SEEDED)
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertEqual(len(self.files()), 1)

    def test_the_worker_decides_the_form_both_ways(self):
        # Skew (#9058): the prompt passes no flag, so an operator of any
        # release works with either worker image. Without the task directory
        # named (an adapter that doesn't read text_file, or a turn with no
        # delegate tool) the slices print inline, as before, and no file is
        # written; with it, files, and the next step names text_file.
        self.saved_runs(1)
        code, lines = self.run_slices(SEEDED, GEMMA, task_files=False)
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1], ur.SLICES_NEXT_STEP_FORMAT.format(count=2))
        for line in lines[:-1]:
            self.assertTrue(line.split(" ", 1)[1].startswith(ur.STATE_SLICE_PREFIX), line[:80])
        self.assertEqual(self.files(), [])
        code, lines = self.run_slices(SEEDED, GEMMA)
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1], ur.TASK_FILES_NEXT_STEP_FORMAT.format(count=2))
        self.assertEqual([Path(line.split(" ", 1)[1]).parent for line in lines[:-1]], [self.task_dir] * 2)
        self.assertNotIn("text_file", ur.SLICES_NEXT_STEP_FORMAT)

    def test_a_run_over_one_calls_width_splits_its_delegate_calls(self):
        # lapis2002 on #9068: 17 clusters were told to call once with 17
        # tasks, which every install refuses. Over the gateway's built
        # maximum width the step asks for consecutive calls of at most that
        # many; at or under it the single call stands unchanged.
        gateway = (Path(__file__).resolve().parents[5] / "a2a/gateway/config.go").read_text()
        self.assertIn(f"const delegationWidthBuiltMax = {ur.DELEGATE_WIDTH_BUILT_MAX}\n", gateway)
        self.saved_runs(1)
        targets = [f"{PROJECT}/{LOCATION}/c{i:02d}" for i in range(17)]
        for task_files, fmt in ((True, ur.TASK_FILES_NEXT_STEP_FORMAT), (False, ur.SLICES_NEXT_STEP_FORMAT)):
            with self.subTest(task_files=task_files):
                code, lines = self.run_slices(*targets, task_files=task_files)
                self.assertEqual(code, 0)
                self.assertEqual(len(lines), 18)
                step = lines[-1]
                self.assertTrue(step.startswith(ur.SLICES_NEXT_STEP_PREFIX))
                self.assertNotIn("once", step)
                for part in ("2 times", "one call after another", "at most 10 of the 17 cluster tasks", "in the order of the lines above", "Read nothing and run nothing else until every result is in"):
                    self.assertIn(part, step)
                self.assertEqual(ur.next_step_text(fmt, 10), fmt.format(count=10))
                self.assertIn("3 times", ur.next_step_text(fmt, 21))

    def test_an_empty_task_directory_name_is_the_inline_form(self):
        self.saved_runs(1)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.dict(os.environ, {ur.DELEGATE_TASK_DIR_ENV: ""}):
            self.assertEqual(ur.main(["--scope-projects", PROJECT, "--full", "--slices", SEEDED]), 0)
        self.assertTrue(out.getvalue().splitlines()[0].split(" ", 1)[1].startswith(ur.STATE_SLICE_PREFIX))

    def test_the_next_step_names_text_file_and_no_text(self):
        text = ur.TASK_FILES_NEXT_STEP_FORMAT.format(count=3)
        self.assertTrue(text.startswith(ur.SLICES_NEXT_STEP_PREFIX))
        for part in ("delegate now", "3 cluster task(s)", "text_file the path on that line, exactly as printed", "with no text", "Read nothing and run nothing else until every result is in"):
            self.assertIn(part, text)

    def test_the_names_and_paths_match_the_worker_adapters(self):
        adapter = Path(__file__).resolve().parents[5] / "a2a/worker-adapter/delegatetaskfile.go"
        prompt = SlicesNextStepTest.PROMPT
        if not adapter.is_file() or not prompt.is_file():
            self.skipTest("the Go sources are not beside these scripts")
        go = adapter.read_text()
        self.assertIn(f'EnvDelegateTaskDir     = "{ur.DELEGATE_TASK_DIR_ENV}"', go)
        self.assertIn(f'DefaultDelegateTaskDir = "{ur.DELEGATE_TASK_DIR_DEFAULT}"', go)
        self.assertIn("regexp.MustCompile(`^" + ur.DELEGATE_TASK_FILE_NAME.pattern.removeprefix("\\A").removesuffix("\\Z") + "$`)", go)
        self.assertIn(f'upgradeRetroCollector      = "{ur.INSTALLED_COLLECTOR}"', prompt.read_text())
        self.assertNotIn("--task-files", prompt.read_text())
        self.assertIn("either the path of a file holding that cluster's whole task or that cluster's slice line", prompt.read_text())
        # The adapter names the directory to a delegating turn's tool
        # children: the collector's sign that text_file is read.
        self.assertIn("EnvDelegateTaskDir,", (adapter.parent / "childenv.go").read_text())
        payload = adapter.parents[1] / "lib/payload.go"
        self.assertIn(f"const DelegateTextCap = {ur.DELEGATE_TEXT_CAP // 1024} * 1024", payload.read_text())
