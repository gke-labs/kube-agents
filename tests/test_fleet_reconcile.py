"""The fleet reconcile applies the stack it was given and refuses the plan it was not.

`hack/fleet_reconcile.py` holds a write credential on every pool project's
fleet, so these tests pin what bounds it. It applies only the plan it
inspected: a delete or a replace is applied only on an address the committed
allowlist declares, anything else is refused and named, never applied. It
holds a project only through Boskos, as many at a time as its workers, and
gives every one back, on success, on a refusal, on a fault, on SIGTERM. It
never starts a project its budget cannot fit, and stops when main's fleet
tree moves. `--drifted` reads exactly the projects the fixture-state scan
marks drifted. A project Boskos will not hand over is busy or not reached, not
failed, and the next run gets it; an `--all` run that reached no project at
all is red, so a day on which nothing applied is never green, unless main
moved under it before the first project, which is the next run's work.

The shared walk in `hack/boskos_pool.py` is covered here for what the sweep's
tests do not reach: acquiring one project by name.
"""

import argparse
import importlib.util
import hashlib
import io
import json
import pathlib
import re
import subprocess
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

from tests.testing import termination_handlers

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE_PATH = _REPO_ROOT / "hack" / "fleet_reconcile.py"

_spec = importlib.util.spec_from_file_location("fleet_reconcile", _MODULE_PATH)
reconcile = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reconcile)
boskos_pool = reconcile.boskos_pool

BOSKOS = "http://boskos.test"
OWNER = "test-owner"
P7 = "kube-agents-evals-7"
P8 = "kube-agents-evals-8"
# Bounded wait for worker-synchronization events in multi-worker tests so a
# broken stop path fails an assertion instead of hanging the suite.
WORKER_SYNC_TIMEOUT_SECONDS = 5.0


def _http_error(code, url):
    return urllib.error.HTTPError(url, code, "status %d" % code, {}, io.BytesIO(b""))


def _plan(*changes):
    return json.dumps({"resource_changes": [{"address": address, "change": {"actions": list(actions)}} for actions, address in changes]})


UPDATE_ONLY = _plan((["update"], "google_container_cluster.seeded_b"))
CREATE_AND_UPDATE = _plan((["create"], "google_compute_disk.orphan"), (["update"], "google_container_cluster.seeded_b"), (["no-op"], "google_service_account.fleet_reader"))
REPLACE = _plan((["delete", "create"], "google_container_node_pool.seeded_a_idle"), (["update"], "google_container_cluster.seeded_b"))
REPLACE_NO_SURGE = _plan((["delete", "create"], "google_container_node_pool.no_surge_pool"), (["update"], "google_container_cluster.seeded_b"))
DELETE = _plan((["delete"], "google_compute_disk.orphan"))
FORGET = _plan((["forget"], "google_compute_disk.orphan"), (["update"], "google_container_cluster.seeded_b"))
KNOWN = {P7, P8}

# The fleet tree is a hash over the stack's inputs under bench/tf/fleet as
# `git ls-tree -z` lists them; the recipe is pinned here, independent of the
# code: sha256 over the sorted input entries joined by NUL, docs left out.
LS_TREE_HEAD = ["ls-tree", "-r", "-z", "--full-tree", "HEAD", "--", "bench/tf/fleet"]
LS_TREE_FETCHED = ["ls-tree", "-r", "-z", "--full-tree", "FETCH_HEAD", "--", "bench/tf/fleet"]
FLEET_INPUTS = {"main.tf": "aaa1", "versions.tf": "aaa2", ".terraform.lock.hcl": "aaa3", "reconcile-allow.json": "aaa4", "seeded_b_pin.py": "aaa5"}
FLEET_DOCS = {"README.md": "doc1", "fixtures.json": "fix1"}


def _scrubbed_git_env():
    """An environment the developer's git cannot reach: every inherited GIT_*
    variable dropped (config injected by a parent `git -c`, an exported
    GIT_DIR, GIT_OBJECT_DIRECTORY, ...), no global or system config, a fixed
    identity. Every test that shells out to git passes it as env=."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k == "GIT_EXEC_PATH"}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return env


def _fleet_lines(**blobs):
    return sorted("100644 blob %s\tbench/tf/fleet/%s" % (sha, name) for name, sha in blobs.items())


def _fleet_listing(**blobs):
    # As `git ls-tree -z` prints it: NUL between entries, paths unquoted.
    return "\0".join(_fleet_lines(**blobs))


def _fleet_hash(**inputs):
    return hashlib.sha256("\0".join(_fleet_lines(**inputs)).encode()).hexdigest()


FLEET_A = _fleet_listing(**FLEET_INPUTS, **FLEET_DOCS)
FLEET_A_DOCS_MOVED = _fleet_listing(**FLEET_INPUTS, **{"README.md": "doc2", "fixtures.json": "fix2"})
FLEET_B = _fleet_listing(**{**FLEET_INPUTS, "main.tf": "bbb1"}, **FLEET_DOCS)
TREE_A = _fleet_hash(**FLEET_INPUTS)
TREE_B = _fleet_hash(**{**FLEET_INPUTS, "main.tf": "bbb1"})


class _Tofu:
    """A stand-in for `tofu`: plays back one plan per project and records the calls."""

    def __init__(self, plans=None, plan_exit=None, fail=None, states=None):
        self.plans = plans or {}
        # `tofu show -json -no-color` with no plan file: the project's state.
        self.states = states or {}
        self.plan_exit = plan_exit or {}
        self.fail = fail or {}
        self.calls = []
        self.project = None

    def __call__(self, argv, cwd=None, timeout=None, **_):
        self.calls.append(list(argv))
        assert argv[0] == "tofu", argv
        verb = argv[1]
        for arg in argv:
            if arg.startswith("-backend-config=bucket="):
                self.project = arg.split("=", 2)[2].removesuffix("-tf-state")
        if verb in self.fail:
            failure = self.fail[verb]
            if isinstance(failure, Exception):
                raise failure
            return subprocess.CompletedProcess(argv, 1, "", failure)
        if verb == "plan":
            return subprocess.CompletedProcess(argv, self.plan_exit.get(self.project, reconcile.PLAN_HAS_CHANGES), "", "")
        if verb == "show" and "-no-color" in argv:
            state = self.states.get(self.project, json.dumps({"values": {"root_module": {"resources": []}}}))
            if isinstance(state, Exception):
                raise state
            return subprocess.CompletedProcess(argv, 0, state, "")
        if verb == "show":
            return subprocess.CompletedProcess(argv, 0, self.plans[self.project], "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def verbs(self):
        return [call[1] for call in self.calls]


def _gcloud_ok(argv, **_):
    return subprocess.CompletedProcess(argv, 0, "", "")


def setUpModule():
    # boskos_pool holds every lease a second before releasing it (its cache
    # lag); the reconcile's holds last minutes, so nothing here depends on it.
    # The applied.json marker goes through gcloud, which the suite never runs.
    global _real_pool_pause, _real_gcloud, _TERMINATION_HANDLERS
    _TERMINATION_HANDLERS = termination_handlers.install()
    _real_pool_pause = boskos_pool.pause
    boskos_pool.pause = lambda seconds: None
    _real_gcloud = reconcile.gcloud_runner
    reconcile.gcloud_runner = _gcloud_ok


def tearDownModule():
    try:
        boskos_pool.pause = _real_pool_pause
        reconcile.gcloud_runner = _real_gcloud
    finally:
        _TERMINATION_HANDLERS.uninstall()


class _Boskos:
    """A stand-in for the Boskos server: `free` in order for /acquire, by name for /acquirebystate."""

    def __init__(self, free=(), release_errors=None):
        self.free = list(free)
        self.release_errors = release_errors or {}
        self.acquired = []
        self.released = []
        self.resets = []
        self.beats = []
        self.walked = 0

    def __call__(self, request, timeout=None):
        url = request.full_url
        query = dict(part.split("=", 1) for part in url.split("?", 1)[1].split("&"))
        action = url.split("?", 1)[0].rsplit("/", 1)[1]
        if action == "update":
            assert query["state"] == reconcile.HOLD_STATE and query["owner"] == OWNER, query
            self.beats.append(query["name"])
            return io.BytesIO(b"")
        if action == "reset":
            self.resets.append(query)
            return io.BytesIO(b"{}")
        if action == "acquire":
            assert query["dest"] == reconcile.HOLD_STATE and query["state"] == "free", query
            self.walked += 1
            if not self.free:
                raise _http_error(404, url)
            name = self.free.pop(0)
            self.acquired.append(name)
            return io.BytesIO(json.dumps({"name": name}).encode())
        if action == "acquirebystate":
            assert query["dest"] == reconcile.HOLD_STATE and query["state"] == "free", query
            name = query["names"]
            if name not in self.free:
                raise _http_error(404, url)
            self.free.remove(name)
            self.acquired.append(name)
            return io.BytesIO(json.dumps([{"name": name}]).encode())
        if action == "release":
            assert query["dest"] == "free" and query["owner"] == OWNER, query
            failure = self.release_errors.get(query["name"])
            if failure is not None:
                raise failure
            self.released.append(query["name"])
            return io.BytesIO(b"")
        raise AssertionError("unexpected Boskos call %s" % url)


class PlanInspectionTest(unittest.TestCase):
    def test_an_in_place_plan_is_applied(self):
        tofu = _Tofu({P7: UPDATE_ONLY})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)
        self.assertEqual(detail, "0 to add, 1 to change, 0 to replace, 0 to destroy, 0 refused")
        self.assertEqual(tofu.verbs(), ["init", "plan", "show", "apply"])
        self.assertEqual(tofu.calls[3][-1], tofu.calls[2][-1], "apply takes the plan file show inspected")
        self.assertIn("-var=project_id=%s" % P7, tofu.calls[1])
        self.assertIn("-backend-config=bucket=%s-tf-state" % P7, tofu.calls[0])
        self.assertIn("-backend-config=prefix=seeded-fleet", tofu.calls[0])
        self.assertIn("-lockfile=readonly", tofu.calls[0], "the committed lock chooses the providers")

    def test_the_fleet_stack_commits_a_lock_file_that_matches_its_constraints(self):
        lock = (reconcile.FLEET_DIR / ".terraform.lock.hcl").read_text()
        versions = (reconcile.FLEET_DIR / "versions.tf").read_text()
        for provider in ("google", "kubernetes", "external"):
            self.assertIn(f'provider "registry.opentofu.org/hashicorp/{provider}"', lock)
        constraints = re.findall(r'version\s*=\s*"(~> [\d.]+)"', versions)
        self.assertEqual(len(constraints), 3, "one `~>` constraint per provider; another form needs this test and the lock re-done")
        for constraint in constraints:
            self.assertIn(f'constraints = "{constraint}"', lock)
        # One h1 hash per locked platform per provider: linux_amd64 for the
        # periodic, darwin for the hands that run it locally.
        for block in lock.split('provider "')[1:]:
            self.assertGreaterEqual(block.count('"h1:'), 3, block[:60])

    def test_a_create_is_a_reconcile_not_a_refusal(self):
        # The orphan disk a cleanup deleted comes back; that is the point.
        tofu = _Tofu({P7: CREATE_AND_UPDATE})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual((outcome, detail), (reconcile.OUTCOME_APPLIED, "1 to add, 1 to change, 0 to replace, 0 to destroy, 0 refused"))

    def test_a_replace_is_refused_and_named_before_anything_is_applied(self):
        tofu = _Tofu({P7: REPLACE})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_REFUSED)
        self.assertIn("delete+create google_container_node_pool.seeded_a_idle", detail)
        self.assertNotIn("apply", tofu.verbs())

    def test_the_no_surge_pool_replace_is_applied_and_counted(self):
        # The one replacement the stack asks for on purpose: the pool is replaced
        # at a minor roll because an in-place update waits out its budget.
        tofu = _Tofu({P7: REPLACE_NO_SURGE})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)
        self.assertIn("1 to replace", detail)
        self.assertIn("apply", tofu.verbs())

    def test_a_delete_is_refused(self):
        tofu = _Tofu({P7: DELETE})
        outcome, _ = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_REFUSED)
        self.assertNotIn("apply", tofu.verbs())

    def test_an_action_that_is_not_a_create_or_update_is_refused(self):
        # `forget` drops a resource from state; a later tofu may add others.
        tofu = _Tofu({P7: FORGET})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_REFUSED)
        self.assertIn("forget google_compute_disk.orphan", detail)
        self.assertIn("1 refused", detail)
        self.assertNotIn("apply", tofu.verbs())

    def test_a_show_that_is_json_but_not_an_object_is_that_projects_failure(self):
        for body in ("[]", "null", "{}", '{"resource_changes": null}', '{"resource_changes": []}', '{"resource_changes": [null]}', '{"resource_changes": {"a": {}}}', '{"resource_changes": 5}', '{"resource_changes": "abc"}', '{"resource_changes": [{"address": "a", "change": "x"}]}', '{"resource_changes": [{"address": "a", "change": {"actions": [null]}}]}', '{"resource_changes": [{"address": "a", "change": {"actions": 5}}]}',
                     # Falsy wrong types must be refused as loudly as truthy ones.
                     '{"resource_changes": 0}', '{"resource_changes": false}', '{"resource_changes": ""}', '{"resource_changes": {}}',
                     '{"resource_changes": [{"address": "a", "change": []}]}', '{"resource_changes": [{"address": "a", "change": 0}]}', '{"resource_changes": [{"address": "a", "change": {"actions": 0}}]}', '{"resource_changes": [{"address": "a", "change": {"actions": {}}}]}', '{"resource_changes": [{"address": "a", "change": {"actions": ""}}]}',
                     # The one falsy list: a shape the format never emits, so refused, not skipped.
                     '{"resource_changes": [{"address": "a", "change": {"actions": []}}]}'):
            tofu = _Tofu({P7: body})
            outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
            self.assertEqual(outcome, reconcile.OUTCOME_FAILED, body)
            self.assertTrue(detail.startswith("tofu show"), detail)

    def test_a_plan_with_nothing_to_do_applies_nothing(self):
        tofu = _Tofu({}, plan_exit={P7: reconcile.PLAN_NO_CHANGES})
        outcome, _ = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_UNCHANGED)
        self.assertEqual(tofu.verbs(), ["init", "plan"])

    def test_dry_run_plans_and_inspects_without_applying(self):
        tofu = _Tofu({P7: UPDATE_ONLY})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu, dry_run=True)
        self.assertEqual(outcome, reconcile.OUTCOME_PLANNED)
        self.assertIn("update google_container_cluster.seeded_b", detail)
        self.assertEqual(tofu.verbs(), ["init", "plan", "show"])

    def test_a_failing_init_is_that_projects_failure(self):
        tofu = _Tofu({}, fail={"init": "Error: storage: bucket doesn't exist"})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_FAILED)
        self.assertIn("tofu init exited 1", detail)
        self.assertIn("bucket doesn't exist", detail)

    def test_a_plan_that_errors_is_a_failure_not_a_change(self):
        # Exit 1 from -detailed-exitcode is an error; only 0 and 2 are answers.
        tofu = _Tofu({}, fail={"plan": "Error: Failed to load plugin schemas"})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_FAILED)
        self.assertIn("tofu plan exited 1", detail)

    def test_a_tofu_that_hits_the_ceiling_is_a_failure(self):
        tofu = _Tofu({P7: UPDATE_ONLY}, fail={"apply": subprocess.TimeoutExpired(["tofu", "apply"], 5)})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu, timeout=5)
        self.assertEqual(outcome, reconcile.OUTCOME_FAILED)
        self.assertIn("did not finish within 5s", detail)
        self.assertIn("force-unlock", detail, "a kill at the ceiling leaves the lock; the line says so, and that the next run tells")
        self.assertNotIn(": tofu force-unlock", detail, "no instruction the runbook says not to follow yet")

    def test_a_ceiling_cut_inside_init_says_nothing_is_locked(self):
        # init touches no state, so the line must not carry the lock word the
        # bot keys on: an operator is not sent to force-unlock.
        tofu = _Tofu({}, fail={"init": subprocess.TimeoutExpired(["tofu", "init"], 5)})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu, timeout=5)
        self.assertEqual(outcome, reconcile.OUTCOME_FAILED)
        self.assertIn("did not finish within 5s", detail)
        self.assertIn("nothing is locked", detail)
        self.assertNotIn("force-unlock", detail)
        self.assertEqual(tofu.verbs(), ["init"])

    def test_a_show_that_is_not_json_is_a_failure(self):
        tofu = _Tofu({P7: "<html>"})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_FAILED)
        self.assertIn("not JSON", detail)


class TargetsTest(unittest.TestCase):
    def test_drifted_projects_are_exactly_the_scans_drift_map(self):
        document = {
            "projects": {
                P8: {"roles": {"crashloop-workload": {"state": "drifted", "detail": ["x"]}}},
                P7: {"roles": {"crashloop-workload": {"state": "healthy", "detail": []}, "idle-pool": {"state": "not_checked", "detail": ["y"]}}},
                "kube-agents-evals-9": {"roles": {"idle-pool": {"state": "drifted", "detail": []}}},
            }
        }
        self.assertEqual(reconcile.drifted_projects(document), [P8, "kube-agents-evals-9"])

    def test_a_project_whose_only_drift_no_re_apply_clears_is_skipped(self):
        # #4005: the age gate and a master ahead of its channel; one ordinary line beside them keeps the project.
        age = 'cluster createTime age_hours_ge 24: observed "2026-09-14T12:00:00+00:00", 1.0 hours old'
        ahead = 'cluster currentMasterVersion not_ahead_of_channel: observed "1.34.12-gke.1011000", newer than every 1.34 patch REGULAR offers (newest 1.34.11-gke.1209000)'
        document = {
            "projects": {
                P7: {"roles": {"drift-outlier": {"state": "drifted", "detail": [age]}, "version-laggard": {"state": "drifted", "detail": [ahead]}}},
                P8: {"roles": {"drift-outlier": {"state": "drifted", "detail": [age, "cluster masterAuthorizedNetworksConfig.enabled none_eq true: observed true"]}}},
            }
        }
        # An unset channel on the same op is the stack's to restore, so that project is applied.
        unset = 'cluster currentMasterVersion not_ahead_of_channel: observed "1.34.12-gke.1011000"; release channel unset'
        document["projects"]["kube-agents-evals-9"] = {"roles": {"version-laggard": {"state": "drifted", "detail": [unset]}}}
        self.assertEqual(reconcile.drifted_projects(document), [P8, "kube-agents-evals-9"])

    def test_a_scan_with_no_drift_targets_nothing(self):
        self.assertEqual(reconcile.drifted_projects({"projects": {P7: {"roles": {}}}}), [])
        self.assertEqual(reconcile.drifted_projects({}), [])

    def test_the_scan_is_read_from_gcs_with_gcloud(self):
        def gcloud(argv, **_):
            self.assertEqual(argv, ["gcloud", "storage", "cat", reconcile.DEFAULT_FIXTURE_STATE])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"projects": {}}), "")

        self.assertEqual(reconcile.load_fixture_state(reconcile.DEFAULT_FIXTURE_STATE, runner=gcloud), {"projects": {}})

    def test_a_missing_gcloud_is_named_not_called_a_service(self):
        def no_gcloud(argv, **_):
            raise FileNotFoundError(2, "No such file or directory", "gcloud")

        with self.assertRaises(reconcile.ReconcileError) as raised:
            reconcile.load_fixture_state(reconcile.DEFAULT_FIXTURE_STATE, runner=no_gcloud)
        self.assertIn("could not run gcloud", str(raised.exception))

    def test_a_missing_local_scan_file_is_named_not_called_a_service(self):
        with self.assertRaises(reconcile.ReconcileError) as raised:
            reconcile.load_fixture_state("/no/such/fixture-state.json")
        self.assertIn("could not read /no/such/fixture-state.json", str(raised.exception))
        with self.assertRaises(reconcile.ReconcileError):
            reconcile.pool_projects("/no/such/ci-deploy.sh")

    def test_an_unreadable_scan_is_a_fault(self):
        def gcloud(argv, **_):
            return subprocess.CompletedProcess(argv, 1, "", "AccessDeniedException: 403")

        with self.assertRaises(reconcile.ReconcileError):
            reconcile.load_fixture_state(reconcile.DEFAULT_FIXTURE_STATE, runner=gcloud)

    def test_the_pool_size_is_the_mapping_in_ci_deploy(self):
        # The walk's bound; every registered project is a row there.
        self.assertGreaterEqual(reconcile.pool_size(), 30)


class LeaseTest(unittest.TestCase):
    def test_a_named_project_is_acquired_by_name_applied_and_released(self):
        boskos = _Boskos(free=[P7, P8])
        tofu = _Tofu({P7: UPDATE_ONLY})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=tofu, known=KNOWN)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual((boskos.acquired, boskos.released), ([P7], [P7]))
        self.assertEqual(boskos.free, [P8], "the project not named was never touched")

    def test_a_named_project_that_is_not_free_is_busy_not_failed(self):
        boskos = _Boskos(free=[P8])
        tofu = _Tofu({})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=tofu, known=KNOWN)
        self.assertEqual(outcomes[P7], (reconcile.OUTCOME_BUSY, reconcile.REASON_BUSY))
        self.assertIn("not registered", reconcile.REASON_BUSY, "Boskos's 404 does not say which, so the line names both")
        self.assertEqual(tofu.calls, [])
        self.assertNotIn(reconcile.OUTCOME_BUSY, reconcile.FAILING_OUTCOMES)

    def test_a_name_outside_the_pool_mapping_fails_before_boskos_is_asked(self):
        def no_boskos(request, timeout=None):
            raise AssertionError("Boskos was called: %s" % request.full_url)

        tofu = _Tofu({})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", no_boskos):
            outcomes = reconcile.reconcile_named(["kube-agents-evals-99"], BOSKOS, OWNER, runner=tofu, known=KNOWN)
        self.assertEqual(outcomes["kube-agents-evals-99"], (reconcile.OUTCOME_FAILED, reconcile.REASON_UNMAPPED))
        self.assertEqual(tofu.calls, [])

    def test_the_default_mapping_is_the_one_in_ci_deploy(self):
        self.assertIn("kube-agents-evals-3", reconcile.pool_projects())
        self.assertEqual(len(reconcile.pool_projects()), reconcile.pool_size())

    def test_a_refused_project_is_released(self):
        boskos = _Boskos(free=[P7])
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=_Tofu({P7: REPLACE}), known=KNOWN)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_REFUSED)
        self.assertEqual(boskos.released, [P7])

    def test_a_termination_during_a_hold_releases_the_project(self):
        # The hold's finally, not the runner: the runner raises on its first call.
        boskos = _Boskos(free=[P7])

        def terminated(argv, **_):
            raise boskos_pool.Terminated("signal 15")

        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=terminated, known=KNOWN)
        self.assertEqual(boskos.released, [P7])

    def test_a_release_that_fails_is_that_projects_failure(self):
        boskos = _Boskos(free=[P7], release_errors={P7: _http_error(500, BOSKOS)})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_FAILED)
        self.assertIn("release failed", outcomes[P7][1])

    def test_a_release_that_fails_before_a_termination_is_on_the_record(self):
        # The report main writes on the way out must not say a project was
        # applied when its release failed and it sits in the hold state.
        def tofu(argv, **_):
            if "kube-agents-evals-8-tf-state" in " ".join(argv):
                raise boskos_pool.Terminated("signal 2")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8], release_errors={P7: _http_error(502, BOSKOS)})
        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, outcomes=outcomes)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_FAILED)
        self.assertIn("release failed", outcomes[P7][1])

    def test_a_terminated_project_whose_release_also_fails_keeps_its_interrupted_outcome(self):
        # The force-unlock hint must survive: the release failure joins the
        # interrupted reason rather than replacing it.
        def tofu(argv, **_):
            if "kube-agents-evals-8-tf-state" in " ".join(argv):
                raise boskos_pool.Terminated("signal 2")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8], release_errors={P8: _http_error(502, BOSKOS)})
        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, outcomes=outcomes)
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_INTERRUPTED)
        self.assertIn("force-unlock", outcomes[P8][1])
        self.assertIn("release failed", outcomes[P8][1])

    def test_a_named_projects_release_failure_before_a_termination_is_on_the_record(self):
        # The --project and --drifted path (reconcile_named): a release refused, then a
        # termination raised by the unblock, must still record the failure.
        class _Boskos_signalling_release(_Boskos):
            def __call__(self, request, timeout=None):
                if "/release?" in request.full_url:
                    os.kill(os.getpid(), signal.SIGINT)
                return super().__call__(request, timeout)

        boskos = _Boskos_signalling_release(free=[P7], release_errors={P7: _http_error(502, BOSKOS)})
        outcomes = {}
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        try:
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN, outcomes=outcomes)
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_FAILED)
        self.assertIn("release failed", outcomes[P7][1])

    def test_no_lease_asks_boskos_nothing_and_takes_a_project_outside_the_pool(self):
        # The dev-project path: no Boskos, and no mapping check, since the
        # check exists only to stop a typo reading as busy at Boskos.
        def no_boskos(request, timeout=None):
            raise AssertionError("Boskos was called: %s" % request.full_url)

        dev = "my-dev-project"
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", no_boskos), mock.patch.object(
            reconcile, "pool_projects", side_effect=AssertionError("the mapping was read on the dev-project path")
        ):
            outcomes = reconcile.reconcile_named([P7, dev], BOSKOS, OWNER, lease=False, runner=_Tofu({P7: UPDATE_ONLY, dev: UPDATE_ONLY}))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(outcomes[dev][0], reconcile.OUTCOME_APPLIED)

    def test_the_pool_walk_applies_every_free_project_once_and_releases_each(self):
        boskos = _Boskos(free=[P7, P8])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: CREATE_AND_UPDATE})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN)
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_APPLIED})
        self.assertEqual(sorted(boskos.released), [P7, P8])
        self.assertEqual(tofu.verbs().count("apply"), 2)

class MainTest(unittest.TestCase):
    def _main(self, argv, boskos, tofu, scan=None):
        """main() with the process-wide signal handlers patched, so the test
        runner keeps its own SIGINT/SIGTERM behaviour after this class."""
        stderr = io.StringIO()
        load = mock.patch.object(reconcile, "load_fixture_state", lambda source, runner=None: scan) if scan is not None else mock.patch.object(reconcile, "load_fixture_state", reconcile.load_fixture_state)
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
            reconcile, "tofu_runner", tofu
        ), mock.patch.object(reconcile.signal, "signal") as installed, mock.patch("sys.stdout", io.StringIO()), mock.patch(
            "sys.stderr", stderr
        ), load:
            rc = reconcile.main(argv + ["--boskos-server", BOSKOS, "--boskos-owner", OWNER])
        self.assertEqual(sorted(c.args[0] for c in installed.call_args_list), sorted(reconcile.TERMINATION_SIGNALS))
        for c in installed.call_args_list:
            self.assertIs(c.args[1], boskos_pool.terminate)
        return rc, stderr.getvalue()

    def test_a_refusal_exits_one_and_names_the_project(self):
        rc, stderr = self._main(["--project", P7], _Boskos(free=[P7]), _Tofu({P7: REPLACE}))
        self.assertEqual(rc, reconcile.EXIT_FAILED)
        self.assertIn(P7, stderr)

    def test_a_run_terminated_mid_walk_has_named_every_project_it_reached(self):
        # The per-project line is printed as each finishes, and the summary
        # is printed on the way out, so a run killed at its deadline still
        # says what it applied and refused.
        calls = []

        def tofu(argv, **_):
            calls.append(argv)
            if "kube-agents-evals-8-tf-state" in " ".join(argv):
                raise boskos_pool.Terminated("signal 2")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", _Boskos(free=[P7, P8])), mock.patch.object(
            reconcile, "tofu_runner", tofu
        ), mock.patch.object(reconcile.signal, "signal"), mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            rc = reconcile.main(["--project", P7, "--project", P8, "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
        self.assertEqual(rc, boskos_pool.TERMINATED_EXIT_CODE)
        self.assertIn(f"{P7}: applied", stdout.getvalue())
        # The project the signal landed in is named, with the recovery: the
        # operator's force-unlock is against that project's state.
        self.assertIn(f"{P8}: interrupted (terminated (signal 2) while tofu ran", stdout.getvalue())
        self.assertIn("force-unlock", stdout.getvalue())
        self.assertIn("reconciled 2 project(s): 1 applied, 0 converged, 0 unchanged, 0 planned, 0 busy, 0 refused or failed, 1 interrupted, 0 not reached", stdout.getvalue())
        self.assertIn(f"terminated (signal 2) after 2 project(s); interrupted in {P8}", stderr.getvalue())

    def test_the_terminated_line_counts_the_projects_the_run_got_through_not_the_drained_ones(self):
        # The drain records every pending project as not reached before the
        # termination propagates; the Chat note quotes this one line.
        outcomes = {P7: (reconcile.OUTCOME_APPLIED, ""), P8: (reconcile.OUTCOME_INTERRUPTED, ""), "kube-agents-evals-9": (reconcile.OUTCOME_NOT_REACHED, reconcile.REASON_NOT_REACHED_TERMINATED)}
        error = []
        with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            rc = reconcile._terminated(boskos_pool.Terminated("signal 15"), outcomes, error)
        self.assertEqual(rc, boskos_pool.TERMINATED_EXIT_CODE)
        self.assertIn(f"terminated (signal 15) after 2 project(s); interrupted in {P8}", error[0])

    def test_drifted_reads_the_scan_resets_strands_and_applies_the_projects_listed(self):
        boskos = _Boskos(free=[P7, P8])
        scan = {"projects": {P8: {"roles": {"idle-pool": {"state": "drifted", "detail": []}}}, P7: {"roles": {"idle-pool": {"state": "healthy", "detail": []}}}}}
        tofu = _Tofu({P8: UPDATE_ONLY})
        rc, _ = self._main(["--drifted"], boskos, tofu, scan=scan)
        self.assertEqual(rc, reconcile.EXIT_OK)
        self.assertEqual(boskos.acquired, [P8])
        # The first show reads the state for the startup-fail VM's reset.
        self.assertEqual(tofu.verbs(), ["init", "show", "plan", "show", "apply"], "the drifted project is applied, not only planned")
        self.assertIn("-var=project_id=%s" % P8, tofu.calls[2])
        self.assertEqual(boskos.resets[0]["state"], reconcile.HOLD_STATE)
        self.assertEqual(boskos.resets[0]["expire"], reconcile.STRANDED_AFTER)

    def test_drifted_skips_and_names_a_project_no_re_apply_clears(self):
        scan = {"projects": {P8: {"roles": {"drift-outlier": {"state": "drifted", "detail": ['cluster createTime age_hours_ge 24: observed "2026-09-14T12:00:00+00:00", 1.0 hours old']}}}}}
        tofu = _Tofu({})
        with mock.patch("builtins.print") as printed:
            rc, _ = self._main(["--drifted"], _Boskos(free=[P8]), tofu, scan=scan)
        self.assertEqual(rc, reconcile.EXIT_OK)
        self.assertEqual(tofu.verbs(), [], "an apply there changes nothing")
        lines = [c.args[0] for c in printed.call_args_list if c.args]
        self.assertIn("skipped, no re-apply clears their drift: %s" % P8, lines)
        self.assertIn("1 project(s) drifted in %s, 0 to re-apply" % reconcile.DEFAULT_FIXTURE_STATE, lines)

    def test_all_asks_for_every_mapped_project_after_resetting_strands_and_applies_each(self):
        # The full-pass arm: every mapped project is asked for by name, held
        # and applied once, and the exit is the outcomes'.
        boskos = _Boskos(free=[P7, P8])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        with mock.patch.object(reconcile, "pool_projects", lambda *a, **k: set(KNOWN)):
            rc, _ = self._main(["--all"], boskos, tofu)
        self.assertEqual(rc, reconcile.EXIT_OK)
        self.assertEqual(boskos.resets[0]["state"], reconcile.HOLD_STATE)
        self.assertEqual(boskos.acquired, [P7, P8])
        self.assertEqual(boskos.released, [P7, P8])
        self.assertEqual(tofu.verbs().count("apply"), 2)

    def test_the_report_is_written_for_a_pass_a_failure_and_a_termination(self):
        # The CI health bot reads it from the job's artifacts; ARTIFACTS is
        # where Prow's pod utilities upload from, so the default lands there.
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "fleet-reconcile.json"
            with mock.patch.dict(os.environ, {reconcile.ARTIFACTS_ENV: tmp}):
                rc, _ = self._main(["--project", P7, "--dry-run"], _Boskos(free=[P7]), _Tofu({P7: UPDATE_ONLY}))
            self.assertEqual(rc, reconcile.EXIT_OK)
            doc = json.loads(report.read_text())
            self.assertEqual((doc["schema_version"], doc["mode"], doc["dry_run"], doc["exit"], doc["exit_code"], doc["error"]), (1, "project", True, "ok", 0, None))
            self.assertEqual(doc["outcomes"][P7]["outcome"], reconcile.OUTCOME_PLANNED)
            self.assertEqual(doc["summary"][reconcile.OUTCOME_PLANNED], 1)
            self.assertTrue(doc["started_at"].endswith("Z") and doc["finished_at"] >= doc["started_at"])
            # A refusal: the exit and the project's reason are in it.
            explicit = pathlib.Path(tmp) / "elsewhere.json"
            rc, _ = self._main(["--project", P7, "--report", str(explicit)], _Boskos(free=[P7]), _Tofu({P7: REPLACE}))
            self.assertEqual(rc, reconcile.EXIT_FAILED)
            doc = json.loads(explicit.read_text())
            self.assertEqual((doc["exit"], doc["outcomes"][P7]["outcome"]), ("failed", reconcile.OUTCOME_REFUSED))
            self.assertIn("1 project(s) not reconciled", doc["error"])
            # No ARTIFACTS and no flag: no report is written anywhere.
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(reconcile, "write_report") as writer:
                os.environ.pop(reconcile.ARTIFACTS_ENV, None)
                self._main(["--project", P7, "--dry-run"], _Boskos(free=[P7]), _Tofu({P7: UPDATE_ONLY}))
            writer.assert_not_called()

    def test_an_unhandled_exception_still_writes_its_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(reconcile, "_run", side_effect=KeyError("boom")), mock.patch.object(reconcile.signal, "signal"):
                with self.assertRaises(KeyError):
                    reconcile.main(["--project", P7, "--report", str(report), "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
            doc = json.loads(report.read_text())
            self.assertEqual((doc["exit"], doc["exit_code"], doc["outcomes"]), ("error", None, {}))
            self.assertEqual(doc["error"], "KeyError: 'boom'", "the report names what killed the run")

    def test_a_terminated_run_still_writes_its_report(self):
        def tofu(argv, **_):
            if argv[1] == "plan":
                raise boskos_pool.Terminated("signal 2")
            return subprocess.CompletedProcess(argv, 0, "", "")
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", _Boskos(free=[P7])), mock.patch.object(reconcile, "tofu_runner", tofu), mock.patch.object(reconcile.signal, "signal"), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = reconcile.main(["--project", P7, "--report", str(report), "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
            self.assertEqual(rc, boskos_pool.TERMINATED_EXIT_CODE)
            doc = json.loads(report.read_text())
            self.assertEqual((doc["exit"], doc["exit_code"], doc["outcomes"][P7]["outcome"]), ("terminated", 143, reconcile.OUTCOME_INTERRUPTED))
            self.assertIn("terminated (signal 2)", doc["error"])

    def test_a_busy_pool_exits_zero(self):
        rc, _ = self._main(["--project", P7], _Boskos(free=[]), _Tofu({}))
        self.assertEqual(rc, reconcile.EXIT_OK)

    def test_an_unmapped_project_exits_one(self):
        rc, stderr = self._main(["--project", "kube-agents-evals-99"], _Boskos(free=[]), _Tofu({}))
        self.assertEqual(rc, reconcile.EXIT_FAILED)
        self.assertIn("kube-agents-evals-99", stderr)

    def test_no_lease_without_a_project_is_refused_by_the_parser(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
            reconcile.main(["--all", "--no-lease"])

    def test_workers_are_refused_outside_all(self):
        # The named and drifted arms walk serially; a worker count there would
        # be recorded in the report as if it applied.
        for argv in (["--drifted", "--workers", "4"], ["--project", P7, "--workers", "2"]):
            with self.assertRaises(SystemExit, msg=argv), mock.patch("sys.stderr", io.StringIO()), mock.patch.object(reconcile.signal, "signal"):
                reconcile.main(argv)

    def test_an_all_run_that_visited_no_project_is_a_failed_build(self):
        # Every mapped project busy (or registered under other names) for the
        # whole budget must not read as a green day on which nothing applied.
        boskos = _Boskos(free=[])
        with mock.patch.object(reconcile, "clock", _Clock()) as clock, mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
            reconcile, "tofu_runner", _Tofu({})
        ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: set(KNOWN)), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()) as stderr:
            def pause(seconds):
                # A real sleep returns late; the drain then reads the budget,
                # not the busy arm, and the run must still be red.
                clock.now += seconds + 1
            with mock.patch.object(reconcile, "pause", pause):
                rc = reconcile.main(["--all", "--budget-seconds", "7200", "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
        self.assertEqual(rc, reconcile.EXIT_FAILED)
        self.assertIn("visited no project", stderr.getvalue())

    def test_the_budget_clock_starts_at_the_first_project_not_at_construction(self):
        # Startup (the main fetch, the Boskos reset) is not charged to the
        # budget: a budget of exactly one ceiling still starts one project.
        clock = _Clock()
        tofu = _tofu_taking(10, clock, {P7: UPDATE_ONLY})
        boskos = _Boskos(free=[P7])
        with mock.patch.object(reconcile, "clock", clock), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            run = reconcile.Run(budget_seconds=60, ceiling_seconds=60)
            clock.now += 30  # startup work before the walk
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, run=run)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)

    def test_a_budget_under_one_ceiling_or_a_ceiling_under_a_second_is_refused_by_the_parser(self):
        # A budget the first project cannot fit would drain every project as
        # not reached and exit green, applying nothing.
        for argv in (["--budget-seconds", "0"], ["--budget-seconds", "1800"], ["--budget-seconds", "-5"], ["--project-ceiling-seconds", "0"], ["--budget-seconds", "100", "--project-ceiling-seconds", "200"]):
            with self.assertRaises(SystemExit, msg=argv), mock.patch("sys.stderr", io.StringIO()), mock.patch.object(reconcile.signal, "signal"):
                reconcile.main(["--all"] + argv)

    def test_a_main_ref_git_cannot_read_fails_the_run_before_anything_is_leased(self):
        # The first check is configuration: a ref that cannot be fetched is
        # not "main has not moved", it is a guard that would be off all run.
        boskos = _Boskos(free=[P7])
        stderr = io.StringIO()
        with mock.patch.object(reconcile, "git_output", _git_whose_fetch_fails), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
            reconcile, "tofu_runner", _Tofu({P7: UPDATE_ONLY})
        ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: {P7}), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", stderr):
            rc = reconcile.main(["--all", "--stop-when-moved", "upstream/main", "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
        self.assertEqual(rc, reconcile.EXIT_FAILED)
        self.assertEqual(boskos.acquired, [])
        self.assertIn("could not resolve host", stderr.getvalue())
        self.assertNotIn("wrong ref", stderr.getvalue(), "a failed fetch says nothing about the checkout or the ref")

    def test_a_termination_during_the_main_fetch_exits_as_terminated(self):
        # Prow aborts a superseded postsubmit; the signal can land in the
        # up-to-120 s fetch before the first lease. The same exit as inside
        # the run: the report says terminated, not error, and no traceback.
        def git(args):
            if args[:1] == ["fetch"]:
                raise boskos_pool.Terminated("signal 15")
            return FLEET_A if args[:1] == ["ls-tree"] else "commit-111"

        boskos = _Boskos(free=[P7])
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(reconcile, "git_output", git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
                reconcile, "tofu_runner", _Tofu({P7: UPDATE_ONLY})
            ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: {P7}), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", stderr):
                rc = reconcile.main(["--all", "--stop-when-moved", "origin/main", "--report", str(report), "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
            doc = json.loads(report.read_text())
        self.assertEqual(rc, boskos_pool.TERMINATED_EXIT_CODE)
        self.assertEqual(boskos.acquired, [])
        self.assertEqual((doc["exit"], doc["exit_code"]), ("terminated", boskos_pool.TERMINATED_EXIT_CODE))
        self.assertIn("terminated (signal 15) after 0 project(s)", stderr.getvalue())

    def test_a_main_ref_without_the_stack_fails_the_run_before_anything_is_leased(self):
        # The ref fetches and resolves, but its tree has no stack: the first
        # check is fatal, as for a ref git cannot read, and nothing is leased.
        def git(args):
            if args[:1] == ["fetch"]:
                return ""
            if args == LS_TREE_FETCHED:
                return _fleet_listing(**FLEET_DOCS)
            return FLEET_A if args[:1] == ["ls-tree"] else "commit-111"

        boskos = _Boskos(free=[P7])
        stderr = io.StringIO()
        with mock.patch.object(reconcile, "git_output", git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
            reconcile, "tofu_runner", _Tofu({})
        ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: {P7}), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", stderr):
            rc = reconcile.main(["--all", "--stop-when-moved", "origin/main", "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
        self.assertEqual(rc, reconcile.EXIT_FAILED)
        self.assertEqual(boskos.acquired, [])
        self.assertIn("no stack inputs", stderr.getvalue())
        self.assertIn("wrong ref", stderr.getvalue(), "the configuration hint belongs to the first check")
        self.assertNotIn("could not read", stderr.getvalue(), "a definite reading is not logged as a failed one")

    def test_a_main_that_moved_before_the_first_project_is_not_reached_and_not_blamed_on_boskos(self):
        def git(args):
            if args[:1] == ["fetch"]:
                return ""
            if args == LS_TREE_FETCHED:
                return FLEET_B
            return FLEET_A if args[:1] == ["ls-tree"] else "commit-111"

        boskos = _Boskos(free=[P7, P8])
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(reconcile, "git_output", git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
                reconcile, "tofu_runner", _Tofu({})
            ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: set(KNOWN)), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", stderr):
                rc = reconcile.main(["--all", "--stop-when-moved", "origin/main", "--report", str(report), "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
            doc = json.loads(report.read_text())
        self.assertEqual(rc, reconcile.EXIT_OK, "main moved under the run; the next run takes it, nothing is wrong")
        self.assertEqual(boskos.acquired, [])
        self.assertEqual({p: v["outcome"] for p, v in doc["outcomes"].items()}, {P7: reconcile.OUTCOME_NOT_REACHED, P8: reconcile.OUTCOME_NOT_REACHED})
        self.assertIn(TREE_B, doc["outcomes"][P7]["detail"])
        self.assertNotIn("visited no project", stderr.getvalue())

    def test_a_main_ref_without_a_remote_is_refused_by_the_parser(self):
        # `--stop-when-moved main` would fetch remote "main", branch "", fail
        # every check and leave the guard off with a warning.
        for bad in ("main", "origin/", "/main"):
            with self.assertRaises(SystemExit, msg=bad), mock.patch("sys.stderr", io.StringIO()), mock.patch.object(reconcile.signal, "signal"):
                reconcile.main(["--all", "--stop-when-moved", bad])


class HoldTest(unittest.TestCase):
    def test_a_held_project_is_heartbeat_while_the_apply_runs(self):
        boskos = _Boskos(free=[P7])

        def slow(project):
            time.sleep(0.3)
            return (reconcile.OUTCOME_APPLIED, "")

        with mock.patch.object(boskos_pool, "HEARTBEAT_SECONDS", 0.05), mock.patch.object(
            boskos_pool.urllib.request, "urlopen", boskos
        ):
            boskos_pool.hold(BOSKOS, OWNER, reconcile.HOLD_STATE, P7, slow, {}, heartbeat=True)
        self.assertGreaterEqual(len(boskos.beats), 2)
        self.assertEqual(boskos.beats[0], P7)
        self.assertEqual(boskos.released, [P7], "released after the last beat")

    def test_the_reconciles_own_holds_are_heartbeat(self):
        # Through reconcile_named and reconcile_pool, not hold() alone: a
        # dropped heartbeat=True in either would hand a mid-apply project to
        # the reaper five minutes in.
        def slow_tofu(argv, **_):
            if argv[1] == "apply":
                time.sleep(0.3)
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        for run in ("named", "pool"):
            boskos = _Boskos(free=[P7])
            with mock.patch.object(boskos_pool, "HEARTBEAT_SECONDS", 0.05), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
                if run == "named":
                    reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=slow_tofu, known=KNOWN)
                else:
                    reconcile.reconcile_pool(BOSKOS, OWNER, runner=slow_tofu, known=KNOWN)
            self.assertGreaterEqual(len(boskos.beats), 2, run)
            self.assertEqual(boskos.released, [P7], run)

    def test_a_termination_during_the_release_still_releases_and_then_propagates(self):
        # The signal is held back across the release: the project goes back to
        # free first, and the termination is delivered after.
        class _Boskos_signalling_release(_Boskos):
            def __call__(self, request, timeout=None):
                if "/release?" in request.full_url:
                    os.kill(os.getpid(), signal.SIGINT)
                return super().__call__(request, timeout)

        boskos = _Boskos_signalling_release(free=[P7])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        outcomes = {}
        stdout = io.StringIO()
        try:
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", stdout):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN, outcomes=outcomes)
            self.assertIs(signal.getsignal(signal.SIGINT), boskos_pool._defer, "later signals are held while the termination unwinds")
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertEqual(boskos.released, [P7], "released before the termination was delivered")
        # The apply that happened is on record and on stdout before the raise.
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertIn(f"{P7}: applied", stdout.getvalue())

    def test_a_termination_during_the_acquire_releases_the_project_and_then_propagates(self):
        # Between the acquire and the armed finally: deferred, then raised
        # before the visit, so the project is acquired, never applied, and
        # given back.
        class _Boskos_signalling_acquire(_Boskos):
            def __call__(self, request, timeout=None):
                out = super().__call__(request, timeout)
                if "/acquirebystate?" in request.full_url:
                    os.kill(os.getpid(), signal.SIGINT)
                return out

        boskos = _Boskos_signalling_acquire(free=[P7])
        tofu = _Tofu({P7: UPDATE_ONLY})
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        try:
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=tofu, known=KNOWN)
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertEqual(boskos.acquired, [P7])
        self.assertEqual(boskos.released, [P7], "acquired, then given back")
        self.assertEqual(tofu.calls, [], "never applied")

    def test_a_second_termination_during_the_release_after_one_in_the_acquire_still_releases(self):
        # The first signal lands during the acquire and is raised by the
        # unblock; the release that follows must still run under held signals,
        # so a second signal during it is deferred rather than skipping it.
        seen = []

        class _Boskos_two_signals(_Boskos):
            def __call__(self, request, timeout=None):
                if "/release?" in request.full_url:
                    seen.append(signal.getsignal(signal.SIGINT))
                    os.kill(os.getpid(), signal.SIGINT)
                out = super().__call__(request, timeout)
                if "/acquirebystate?" in request.full_url:
                    os.kill(os.getpid(), signal.SIGINT)
                return out

        boskos = _Boskos_two_signals(free=[P7])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        try:
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN)
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertEqual(boskos.released, [P7], "the release ran despite the second signal")
        self.assertEqual(seen, [boskos_pool._defer], "the release ran under held signals")
        self.assertEqual(boskos_pool._HOLD_DEPTH, 0)

    def test_a_termination_as_the_release_arms_its_deferral_still_releases(self):
        # The moment between the hold's finally starting and its handlers
        # being held: a signal there is raised out of the swap, and the
        # release must run anyway.
        boskos = _Boskos(free=[P7])
        original = boskos_pool._hold_signals
        blocks = []

        def hooked(block):
            if block:
                blocks.append(True)
                if len(blocks) == 2:
                    os.kill(os.getpid(), signal.SIGINT)
                    time.sleep(0.05)
            return original(block)

        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        try:
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
                boskos_pool, "_hold_signals", hooked
            ), mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_named([P7], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN)
        finally:
            boskos_pool._DEFERRED.clear()
            boskos_pool._HOLD_DEPTH = 0
            signal.signal(signal.SIGINT, previous)
        self.assertEqual(len(blocks), 2, "the signal landed at the release's block")
        self.assertEqual(boskos.released, [P7], "released although the signal landed before the handlers were held")

    def test_a_signal_held_back_is_raised_on_the_unblock_in_that_frame(self):
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        try:
            boskos_pool._hold_signals(True)
            self.assertIs(signal.getsignal(signal.SIGINT), boskos_pool._defer, "deferred while held")
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.05)
            self.assertEqual(boskos_pool._DEFERRED, [signal.SIGINT])
            with self.assertRaises(boskos_pool.Terminated):
                boskos_pool._hold_signals(False)
            self.assertIs(signal.getsignal(signal.SIGINT), boskos_pool._defer, "later signals are held while the termination unwinds")
            self.assertEqual(boskos_pool._DEFERRED, [])
            boskos_pool._hold_signals(True)
            boskos_pool._hold_signals(False)
            self.assertIs(signal.getsignal(signal.SIGINT), boskos_pool.terminate, "the handler is back when no signal is deferred")
        finally:
            boskos_pool._DEFERRED.clear()
            boskos_pool._HOLD_DEPTH = 0
            signal.signal(signal.SIGINT, previous)

    def test_a_raised_termination_holds_later_ones_until_the_next_unblock(self):
        # The gap between a termination being raised and the code unwinding
        # from it reaching its next deferred region: a second signal there is
        # held, and raised at that region's unblock.
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        try:
            with self.assertRaises(boskos_pool.Terminated):
                boskos_pool.terminate(signal.SIGINT, None)
            self.assertIs(signal.getsignal(signal.SIGINT), boskos_pool._defer, "later signals are held")
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.05)
            self.assertEqual(boskos_pool._DEFERRED, [signal.SIGINT])
            boskos_pool._hold_signals(True)
            self.assertEqual(boskos_pool._HOLD_DEPTH, 1)
            with self.assertRaises(boskos_pool.Terminated):
                boskos_pool._hold_signals(False)
            self.assertIs(signal.getsignal(signal.SIGINT), boskos_pool._defer, "later signals remain held while the termination unwinds")
            self.assertEqual(boskos_pool._HOLD_DEPTH, 0)
        finally:
            boskos_pool._DEFERRED.clear()
            boskos_pool._HOLD_DEPTH = 0
            signal.signal(signal.SIGINT, previous)

    def test_the_reset_window_outlasts_one_projects_ceiling_and_its_grace(self):
        # A live apply's project must never be reset to free under it.
        minutes = int(reconcile.STRANDED_AFTER.removesuffix("m"))
        self.assertGreater(minutes * 60, reconcile.PROJECT_TIMEOUT_SECONDS + reconcile.INTERRUPT_GRACE_SECONDS)

    def test_one_deadline_covers_every_tofu_call(self):
        # Four commands do not each get the whole ceiling.
        timeouts = []

        def runner(argv, timeout=None, **_):
            timeouts.append(timeout)
            time.sleep(0.05)
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        reconcile.reconcile_project(P7, runner=runner, timeout=10)
        self.assertEqual(len(timeouts), 4)
        self.assertTrue(all(later < earlier for earlier, later in zip(timeouts, timeouts[1:])), timeouts)


class TofuRunnerTest(unittest.TestCase):
    """The real runner: the ceiling interrupts tofu rather than leaving it, and a tofu that ignores the interrupt is killed."""

    def test_the_ceiling_interrupts_the_child_and_raises(self):
        # A child that inherits SIGINT ignored drops an interrupt that lands
        # before it installs a handler of its own, so a child slower to start
        # than the ceiling would sleep on (#9644). A test process started in
        # the background by a non-interactive shell has it ignored. Exec
        # resets a caught signal to its default, so a handler here gives the
        # child the default disposition from its first instruction.
        script = "import time; time.sleep(30)"
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        started = time.monotonic()
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                reconcile.tofu_runner([sys.executable, "-c", script], timeout=1.0)
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertLess(time.monotonic() - started, 6)

    def test_a_child_that_ignores_the_interrupt_is_killed_after_the_grace(self):
        # Two seconds to install SIG_IGN before the ceiling, and a grace the
        # elapsed time must exceed: the kill arm, not the interrupt arm.
        script = "import signal, time; signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(30)"
        started = time.monotonic()
        with mock.patch.object(reconcile, "INTERRUPT_GRACE_SECONDS", 1.0):
            with self.assertRaises(subprocess.TimeoutExpired):
                reconcile.tofu_runner([sys.executable, "-c", script], timeout=2.0)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 3.0, "the grace was waited out before the kill")
        self.assertLess(elapsed, 8)

    def _stubborn_child(self, tmp):
        """A child that records its pid, ignores SIGINT and sleeps."""
        pidfile = os.path.join(tmp, "pid")
        script = "import os, signal, time; open(%r, 'w').write(str(os.getpid())); signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(30)" % pidfile
        return script, pidfile

    def _assert_dead(self, pidfile):
        pid = int(open(pidfile).read())
        with self.assertRaises(ProcessLookupError, msg="the child is still running detached"):
            os.kill(pid, 0)

    def test_a_second_termination_during_the_grace_kills_the_child(self):
        # A second Ctrl-C must not leave tofu running detached while the
        # project goes back to the pool: the child is dead when the runner
        # raises, and not before the second signal.
        with tempfile.TemporaryDirectory() as tmp:
            script, pidfile = self._stubborn_child(tmp)
            previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
            first = threading.Timer(1.5, os.kill, args=(os.getpid(), signal.SIGINT))
            second = threading.Timer(2.5, os.kill, args=(os.getpid(), signal.SIGINT))
            started = time.monotonic()
            try:
                first.start()
                second.start()
                with mock.patch.object(reconcile, "INTERRUPT_GRACE_SECONDS", 20):
                    with self.assertRaises(boskos_pool.Terminated):
                        reconcile.tofu_runner([sys.executable, "-c", script], timeout=30)
            finally:
                first.cancel()
                second.cancel()
                signal.signal(signal.SIGINT, previous)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 2.5, "the first signal alone does not end it")
            self.assertLess(elapsed, 8, "killed on the second signal, not after the 20 s grace")
            self._assert_dead(pidfile)

    def test_a_termination_during_the_ceilings_grace_is_what_propagates(self):
        # The ceiling fires first, then Prow's SIGINT lands during the grace:
        # the run must stop, not report the project as timed out and walk on.
        with tempfile.TemporaryDirectory() as tmp:
            script, pidfile = self._stubborn_child(tmp)
            previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
            # Two seconds for the child to install SIG_IGN, then the ceiling,
            # then the signal during the grace.
            later = threading.Timer(3.5, os.kill, args=(os.getpid(), signal.SIGINT))
            started = time.monotonic()
            try:
                later.start()
                with mock.patch.object(reconcile, "INTERRUPT_GRACE_SECONDS", 20):
                    with self.assertRaises(boskos_pool.Terminated):
                        reconcile.tofu_runner([sys.executable, "-c", script], timeout=2.0)
            finally:
                later.cancel()
                signal.signal(signal.SIGINT, previous)
            self.assertLess(time.monotonic() - started, 9)
            self._assert_dead(pidfile)

    def test_a_termination_signal_reaches_the_child_before_it_propagates(self):
        # Prow's entrypoint sends SIGINT to this process; with the script's
        # handler installed that is a Terminated, and the child must get its
        # own SIGINT (and the chance to unlock state) before it propagates.
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "interrupted")
            script = (
                "import signal, sys, time\n"
                "signal.signal(signal.SIGINT, lambda *_: (open(%r, 'w').close(), sys.exit(3)))\n"
                "time.sleep(30)\n" % marker
            )
            previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
            # Two seconds for the child to start and install its handler.
            timer = threading.Timer(2.0, os.kill, args=(os.getpid(), signal.SIGINT))
            try:
                timer.start()
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.tofu_runner([sys.executable, "-c", script], timeout=30)
            finally:
                timer.cancel()
                signal.signal(signal.SIGINT, previous)
            self.assertTrue(os.path.exists(marker), "the child never saw SIGINT")

    def test_a_termination_while_tofu_is_starting_still_interrupts_it(self):
        # A signal during Popen is deferred until the handle exists, then
        # takes the forward-and-kill path rather than leaving a child running.
        # Without the deferral the handler raises before the handle is
        # returned, the runner has nothing to forward to or kill, and the
        # child lives on unreaped: the handle is kept here and the child is
        # asserted exited and reaped when the runner raises.
        real_popen = subprocess.Popen
        handles = []

        def popen_then_signal(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            handles.append(proc)
            os.kill(os.getpid(), signal.SIGINT)
            return proc

        with tempfile.TemporaryDirectory() as tmp:
            script, _ = self._stubborn_child(tmp)
            previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
            started = time.monotonic()
            try:
                with mock.patch.object(reconcile.subprocess, "Popen", popen_then_signal):
                    with mock.patch.object(reconcile, "INTERRUPT_GRACE_SECONDS", 1.0):
                        with self.assertRaises(boskos_pool.Terminated):
                            reconcile.tofu_runner([sys.executable, "-c", script], timeout=30)
            finally:
                signal.signal(signal.SIGINT, previous)
            self.assertLess(time.monotonic() - started, 6, "the child was interrupted and killed, not left for 30 s")
            self.assertEqual(len(handles), 1)
            self.assertIsNotNone(handles[0].poll(), "the child is still running, detached from the runner")

    def _signal_before_the_first_deferral(self, handles, fired):
        """boskos_pool._hold_signals with a SIGINT sent to this process on the
        first block after the child exists: the gap between the runner
        catching a termination or the ceiling and its first deferred region."""
        original = boskos_pool._hold_signals

        def hooked(block):
            if block and handles and not fired:
                fired.append(True)
                os.kill(os.getpid(), signal.SIGINT)
            return original(block)

        return hooked

    def _run_with_a_signal_in_the_gap(self, timeout, first_signal_after=None):
        real_popen = subprocess.Popen
        handles, fired = [], []

        def popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            handles.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as tmp:
            script, pidfile = self._stubborn_child(tmp)
            previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
            timer = threading.Timer(first_signal_after, os.kill, args=(os.getpid(), signal.SIGINT)) if first_signal_after else None
            started = time.monotonic()
            try:
                if timer:
                    timer.start()
                with mock.patch.object(reconcile.subprocess, "Popen", popen), mock.patch.object(
                    boskos_pool, "_hold_signals", self._signal_before_the_first_deferral(handles, fired)
                ), mock.patch.object(reconcile, "INTERRUPT_GRACE_SECONDS", 20):
                    with self.assertRaises(boskos_pool.Terminated):
                        reconcile.tofu_runner([sys.executable, "-c", script], timeout=timeout)
            finally:
                if timer:
                    timer.cancel()
                boskos_pool._DEFERRED.clear()
                boskos_pool._HOLD_DEPTH = 0
                signal.signal(signal.SIGINT, previous)
            self.assertEqual(fired, [True], "the gap was reached")
            self.assertLess(time.monotonic() - started, 8, "no grace wait, no 30 s child")
            self._assert_dead(pidfile)

    def test_a_second_termination_before_the_forward_is_deferred_and_kills_the_child(self):
        # The first signal is raised out of communicate; the second lands
        # before the forward's deferral begins. It is held and read at the
        # forward as a stop-now: the child is killed, nothing escapes with it
        # running.
        self._run_with_a_signal_in_the_gap(timeout=30, first_signal_after=1.0)

    def test_a_termination_after_the_ceiling_before_the_forward_still_kills_the_child(self):
        # The ceiling is caught, and a signal lands before the forward's
        # deferral begins: it escapes the except body, and the child is killed
        # on the way out rather than left applying under a released project.
        self._run_with_a_signal_in_the_gap(timeout=1.0)

    def test_a_second_termination_while_the_first_is_being_forwarded_kills_the_child(self):
        # A signal in the window between catching the first termination and
        # forwarding it: deferred, read as "stop now", the child is killed and
        # a Terminated propagates, with no grace wait.
        real_popen = subprocess.Popen

        class _Popen(real_popen):
            def send_signal(self, sig):
                os.kill(os.getpid(), signal.SIGINT)
                return super().send_signal(sig)

        with tempfile.TemporaryDirectory() as tmp:
            script, pidfile = self._stubborn_child(tmp)
            previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
            started = time.monotonic()
            try:
                with mock.patch.object(reconcile.subprocess, "Popen", _Popen), mock.patch.object(reconcile, "INTERRUPT_GRACE_SECONDS", 20):
                    with self.assertRaises(boskos_pool.Terminated):
                        reconcile.tofu_runner([sys.executable, "-c", script], timeout=2.0)
            finally:
                signal.signal(signal.SIGINT, previous)
            self.assertLess(time.monotonic() - started, 8, "no grace wait after a stop-now")
            self._assert_dead(pidfile)

    def test_a_finished_child_is_returned_with_its_output(self):
        result = reconcile.tofu_runner([sys.executable, "-c", "print('hi')"], timeout=10)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "hi"))

    def test_the_child_runs_in_its_own_session(self):
        # A terminal's Ctrl-C goes to the foreground process group; tofu in
        # its own session sees only the one interrupt this process forwards.
        result = reconcile.tofu_runner([sys.executable, "-c", "import os; print(os.getsid(0))"], timeout=10)
        self.assertNotEqual(int(result.stdout.strip()), os.getsid(0))


# ---------------------------------------------------------------------------
# Apply-on-merge: the run budget, the by-name pass over the pool, the stop
# when main moves, the re-stamp outcome, the allowlist, the traceable report
# and the workers. Each guard below was seen red before its code was written.

SEEDED_B = "google_container_cluster.seeded_b"
EXCLUSION = {"maintenance_policy": [{"maintenance_exclusion": [{"exclusion_name": "hold-the-minor-lag", "start_time": "2026-10-01T00:00:00Z", "end_time": "2026-12-30T00:00:00Z"}]}], "min_master_version": "1.34.11", "name": "fleet-seeded-b"}


def _restamped(**after_changes):
    after = json.loads(json.dumps(EXCLUSION))
    after["maintenance_policy"][0]["maintenance_exclusion"][0]["start_time"] = "2026-10-05T00:00:00Z"
    after["maintenance_policy"][0]["maintenance_exclusion"][0]["end_time"] = "2027-01-03T00:00:00Z"
    after.update(after_changes)
    return after


def _plan_with_diff(address, before, after, after_unknown=None, extra=()):
    changes = [{"address": address, "change": {"actions": ["update"], "before": before, "after": after, "after_unknown": after_unknown or {}}}]
    changes += [{"address": a, "change": {"actions": list(acts)}} for acts, a in extra]
    return json.dumps({"resource_changes": changes})


RESTAMP_ONLY = _plan_with_diff(SEEDED_B, EXCLUSION, _restamped())
RESTAMP_AND_UPGRADE = _plan_with_diff(SEEDED_B, EXCLUSION, _restamped(min_master_version="1.34.12"))
RESTAMP_ELSEWHERE = _plan_with_diff("google_container_cluster.seeded_a", EXCLUSION, _restamped())
RESTAMP_UNKNOWN_FIELD = _plan_with_diff(SEEDED_B, EXCLUSION, _restamped(), after_unknown={"node_version": True})
RESTAMP_PLUS_CREATE = _plan_with_diff(SEEDED_B, EXCLUSION, _restamped(), extra=((["create"], "google_compute_disk.orphan"),))


def _allow(triples):
    return [reconcile.AllowEntry(address, why, bool(standing)) for address, why, standing in triples]


class _Boskos_failing_one(_Boskos):
    """A Boskos whose acquire of P8 answers 500."""

    def __call__(self, request, timeout=None):
        if "/acquirebystate?" in request.full_url and "names=%s" % P8 in request.full_url:
            raise _http_error(500, request.full_url)
        return super().__call__(request, timeout)


class _FakeProc:
    """A child as the registry sees it: alive, counting the interrupts it gets."""

    def __init__(self):
        self.signals = 0

    def poll(self):
        return None

    def send_signal(self, sig):
        self.signals += 1


class _Clock:
    """A monotonic clock the tests move by hand."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _tofu_taking(seconds, clock, plans):
    """A _Tofu whose apply advances the fake clock by `seconds`."""
    inner = _Tofu(plans)

    def runner(argv, **kw):
        if argv[1] == "apply":
            clock.now += seconds
        return inner(argv, **kw)

    return runner


class BudgetTest(unittest.TestCase):
    """A run never starts a project it cannot finish inside its budget."""

    def test_a_project_is_not_started_with_less_than_a_ceiling_left(self):
        clock = _Clock()
        tofu = _tofu_taking(50, clock, {P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        boskos = _Boskos(free=[P7, P8])
        with mock.patch.object(reconcile, "clock", clock), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            run = reconcile.Run(budget_seconds=100, ceiling_seconds=60)
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=run)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_NOT_REACHED)
        self.assertIn("budget", outcomes[P8][1])
        self.assertEqual(boskos.acquired, [P7], "the project that was not started was never leased")

    def test_without_a_budget_every_project_is_started(self):
        clock = _Clock()
        tofu = _tofu_taking(5000, clock, {P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        boskos = _Boskos(free=[P7, P8])
        with mock.patch.object(reconcile, "clock", clock), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run())
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_APPLIED})

    def test_the_per_project_deadline_is_the_ceiling(self):
        timeouts = []

        def runner(argv, timeout=None, **_):
            timeouts.append(timeout)
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7])
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            reconcile.reconcile_pool(BOSKOS, OWNER, runner=runner, known={P7}, run=reconcile.Run(budget_seconds=7200, ceiling_seconds=300))
        self.assertTrue(timeouts and all(t <= 300 for t in timeouts), timeouts)

    def test_not_reached_is_counted_and_is_not_a_failure(self):
        clock = _Clock()
        tofu = _tofu_taking(50, clock, {P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        boskos = _Boskos(free=[P7, P8])
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(reconcile, "clock", clock), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
                reconcile, "tofu_runner", tofu
            ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: set(KNOWN)), mock.patch(
                "sys.stdout", stdout
            ), mock.patch("sys.stderr", io.StringIO()):
                rc = reconcile.main(["--all", "--budget-seconds", "100", "--project-ceiling-seconds", "60", "--report", str(report), "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
            doc = json.loads(report.read_text())
        self.assertEqual(rc, reconcile.EXIT_OK)
        self.assertEqual(doc["summary"][reconcile.OUTCOME_NOT_REACHED], 1)
        self.assertEqual((doc["budget_seconds"], doc["ceiling_seconds"]), (100, 60))
        self.assertIn("1 not reached", stdout.getvalue())


class PassTest(unittest.TestCase):
    """`--all` asks for every mapped project by name and keeps asking for the busy ones."""

    def test_every_mapped_project_is_asked_for_by_name_then_the_stray_check_runs(self):
        boskos = _Boskos(free=[P8, P7])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run())
        self.assertEqual(boskos.acquired, [P7, P8], "sorted, by name")
        self.assertEqual(boskos.walked, 1, "the stray check's first acquire finds the pool empty and ends")
        self.assertEqual(sorted(boskos.released), [P7, P8])
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_APPLIED})

    def test_a_complete_pass_still_makes_the_stray_check_when_the_budget_ran_low_during_its_last_project(self):
        # The budget stop is sticky and fires once room is under a ceiling,
        # whether or not anything is left to start. The stray check leases
        # nothing for long and runs no tofu, so a pass that asked for every
        # project still makes it; only a drain or a termination skips it.
        clock = _Clock()
        tofu = _tofu_taking(10, clock, {P7: UPDATE_ONLY})
        boskos = _Boskos(free=[P7])
        with mock.patch.object(reconcile, "clock", clock), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, run=reconcile.Run(budget_seconds=60, ceiling_seconds=60))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(boskos.walked, 1, "the stray check ran after the complete pass")

    def test_a_busy_project_is_asked_for_again_until_it_is_free(self):
        boskos = _Boskos(free=[P7])
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            boskos.free.append(P8)

        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(reconcile, "pause", pause):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(budget_seconds=7200))
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(pauses, [reconcile.POLL_INTERVAL_SECONDS])

    def test_a_project_still_busy_when_the_budget_ends_is_not_reached(self):
        clock = _Clock()
        boskos = _Boskos(free=[P7])

        def pause(seconds):
            # A real sleep returns late: the drain must still say "not free",
            # not blame the budget for a project that was busy all along.
            clock.now += seconds + 1

        tofu = _Tofu({P7: UPDATE_ONLY})
        with mock.patch.object(reconcile, "clock", clock), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(reconcile, "pause", pause):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(budget_seconds=400, ceiling_seconds=60))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_NOT_REACHED)
        self.assertIn("not free", outcomes[P8][1])
        self.assertLessEqual(clock.now, 405)

    def test_a_registration_outside_the_mapping_is_never_asked_for_by_name(self):
        boskos = _Boskos(free=["kube-agents-evals-99", P7])
        tofu = _Tofu({P7: UPDATE_ONLY})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, run=reconcile.Run())
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(boskos.acquired[0], P7, "the mapped project first, by name")


def _git_whose_fetch_fails(args):
    if args[:1] == ["fetch"]:
        raise reconcile.ReconcileError("fetch: could not resolve host")
    return FLEET_A if args[:1] == ["ls-tree"] else "commit-111"


class FleetTreeTest(unittest.TestCase):
    """The fleet tree hashes the stack's inputs and nothing else beside them."""

    def _tree(self, listing):
        calls = []

        def git(args):
            calls.append(list(args))
            return listing

        with mock.patch.object(reconcile, "git_output", git):
            tree = reconcile.fleet_tree("HEAD")
        self.assertEqual(calls, [LS_TREE_HEAD])
        return tree

    def test_the_tree_is_the_pinned_hash_of_the_inputs(self):
        self.assertEqual(self._tree(FLEET_A), TREE_A)
        self.assertEqual(len(TREE_A), 64)

    def test_docs_and_strangers_do_not_move_it_and_each_input_does(self):
        self.assertEqual(self._tree(FLEET_A_DOCS_MOVED), TREE_A, "README.md and fixtures.json are not inputs")
        self.assertEqual(self._tree(_fleet_listing(**FLEET_INPUTS, **FLEET_DOCS, **{"notes.txt": "n1"})), TREE_A, "an unknown file beside the stack is not an input")
        self.assertEqual(self._tree(FLEET_B), TREE_B)
        self.assertNotEqual(TREE_A, TREE_B)
        for name in FLEET_INPUTS:
            moved = _fleet_listing(**{**FLEET_INPUTS, name: "zzz"}, **FLEET_DOCS)
            self.assertNotEqual(self._tree(moved), TREE_A, name)

    def test_a_rev_with_no_inputs_is_an_error_not_a_tree(self):
        # A ref that resolves but lacks the stack (the wrong remote or branch)
        # must fail the run, not read as "main moved" and drain it green.
        with mock.patch.object(reconcile, "git_output", lambda args: ""):
            with self.assertRaises(reconcile.ReconcileError) as caught:
                reconcile.fleet_tree("FETCH_HEAD")
        self.assertIn("no stack inputs", str(caught.exception))
        with mock.patch.object(reconcile, "git_output", lambda args: _fleet_listing(**FLEET_DOCS)):
            with self.assertRaises(reconcile.ReconcileError):
                reconcile.fleet_tree("FETCH_HEAD")

    def test_a_non_ascii_input_name_is_still_an_input(self):
        # `ls-tree -z` prints the path unquoted, so the suffix test sees it.
        listing = _fleet_listing(**FLEET_INPUTS, **{"caf\u00e9.tf": "cccc"}, **FLEET_DOCS)
        self.assertNotEqual(self._tree(listing), TREE_A)

    def test_a_path_that_is_not_utf8_still_hashes(self):
        # ls-tree -z prints raw bytes; git_output decodes with surrogateescape,
        # and the hash encodes them back, so such a name is an input, not a crash.
        listing = _fleet_listing(**FLEET_INPUTS, **{"caf\udce9.tf": "cccc"}, **FLEET_DOCS)
        self.assertNotEqual(self._tree(listing), TREE_A)

    def test_the_hash_does_not_depend_on_the_process_locale(self):
        # git's bytes are decoded as utf-8 here, never by text mode under the
        # process locale: a valid UTF-8 name hashes the same wherever the
        # interpreter runs, so the daily, the postsubmit and a hand run write
        # one value for one tree.
        listing = _fleet_listing(**FLEET_INPUTS, **{"caf\u00e9.tf": "cccc"}).encode("utf-8")

        def run(argv, **kw):
            self.assertNotIn("text", kw)
            return subprocess.CompletedProcess(argv, 0, listing, b"")

        with mock.patch.object(reconcile.subprocess, "run", run), mock.patch.dict(os.environ, {"LC_ALL": "C", "LANG": "C"}):
            tree = reconcile.fleet_tree("HEAD")
        self.assertEqual(tree, _fleet_hash(**FLEET_INPUTS, **{"caf\u00e9.tf": "cccc"}))

    def test_the_scrubbed_git_environment_drops_every_inherited_git_variable(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": "/elsewhere/.git", "GIT_CONFIG_PARAMETERS": "'commit.gpgsign=true'", "GIT_OBJECT_DIRECTORY": "/elsewhere/objects", "GIT_EXEC_PATH": "/usr/lib/git-core", "HOME": os.environ.get("HOME", "/tmp")}):
            env = _scrubbed_git_env()
        self.assertEqual([k for k in env if k.startswith("GIT_") and k not in ("GIT_EXEC_PATH", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")], [])
        self.assertEqual((env["GIT_EXEC_PATH"], env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]), ("/usr/lib/git-core", os.devnull, "1"))

    def test_a_non_utf8_input_name_hashes_through_real_git(self):
        # The index can hold a name the filesystem cannot; `ls-tree -z` prints
        # its raw bytes and git_output decodes them with surrogateescape. Real
        # git, so the decode half is what this pins, not the mock's string.
        with tempfile.TemporaryDirectory() as tmp:
            # The developer's git must not reach the scratch repository: an
            # exported GIT_DIR would make every command below write into the
            # developer's repository, a commit.gpgsign would prompt or fail.
            env = _scrubbed_git_env()

            def git(*args, data=None):
                return subprocess.run([b"git", b"-C", os.fsencode(tmp), *args], check=True, capture_output=True, input=data, env=env).stdout.decode().strip()

            def commit_index():
                git(b"update-ref", b"HEAD", git(b"commit-tree", git(b"write-tree").encode(), b"-m", b"x").encode())

            git(b"init", b"-q")
            blob = git(b"hash-object", b"-w", b"--stdin", data=b"# tf\n").encode()
            for name in (b"bench/tf/fleet/main.tf", b"bench/tf/fleet/caf\xe9.tf", b"bench/tf/fleet/README.md"):
                git(b"update-index", b"--add", b"--cacheinfo", b"100644," + blob + b"," + name)
            commit_index()
            # The script's own git inherits os.environ: the same scrub applies.
            with mock.patch.object(reconcile, "REPO_ROOT", pathlib.Path(tmp)), mock.patch.dict(os.environ, env, clear=True):
                with_name = reconcile.fleet_tree("HEAD")
            git(b"update-index", b"--force-remove", b"bench/tf/fleet/caf\xe9.tf")
            commit_index()
            with mock.patch.object(reconcile, "REPO_ROOT", pathlib.Path(tmp)), mock.patch.dict(os.environ, env, clear=True):
                without_name = reconcile.fleet_tree("HEAD")
        self.assertEqual(len(with_name), 64)
        self.assertNotEqual(with_name, without_name, "the non-UTF-8 .tf counted as an input")

    def test_every_tracked_file_in_the_fleet_directory_is_an_input_or_a_known_bystander(self):
        # A new file kind tofu would read (a tfvars file, a templatefile
        # source) belongs in the inputs and in the postsubmit's trigger: a
        # stranger here is a decision to make, so its arrival is red.
        bystanders = {"README.md", "fixtures.json"}
        # -z, as the script's ls-tree: an unquoted name per entry, so a
        # non-ASCII or space-bearing input is read as the input it is.
        # The scrub nulls the config scopes git reads safe.directory from, and
        # this is a read of the real checkout: assert its trust on the command
        # line, which git honours as protected config (a checkout owned by
        # another uid, a container or shared workspace, would otherwise refuse).
        tracked = subprocess.run(["git", "-C", str(reconcile.REPO_ROOT), "-c", "safe.directory=%s" % reconcile.REPO_ROOT, "ls-files", "-z", "--", reconcile.FLEET_SUBDIR], check=True, capture_output=True, env=_scrubbed_git_env()).stdout.decode("utf-8", "surrogateescape").split("\0")
        tracked = [path for path in tracked if path]
        self.assertGreater(len(tracked), 5)
        strangers = [path for path in tracked if not reconcile.is_fleet_input(path) and path.rsplit("/", 1)[-1] not in bystanders]
        self.assertEqual(strangers, [], "add it to FLEET_INPUT_SUFFIXES/NAMES and the postsubmit's run_if_changed, or to the bystanders here")

    def test_a_newline_inside_a_name_cannot_make_two_stacks_hash_alike(self):
        # Git allows any byte but NUL and "/" in a name. One entry whose path
        # carries "\n100644 blob B\tbench/tf/fleet/b.tf" must not hash like
        # the two entries it imitates: NUL stays the separator all the way.
        two = _fleet_listing(**{"a.tf": "aaaa", "b.tf": "bbbb"})
        forged = "100644 blob aaaa\tbench/tf/fleet/a.tf\n100644 blob bbbb\tbench/tf/fleet/b.tf"
        self.assertNotEqual(self._tree(two), self._tree(forged))
        self.assertEqual(self._tree(two), _fleet_hash(**{"a.tf": "aaaa", "b.tf": "bbbb"}))

    def test_git_output_keeps_carriage_returns_and_only_the_trailing_newline_goes(self):
        # Not text mode: a CR inside a name is a byte of the name, and a path
        # ending in whitespace keeps it; only the trailing LF git adds goes.
        def run(argv, **kw):
            self.assertNotIn("text", kw)
            self.assertNotIn("encoding", kw)
            return subprocess.CompletedProcess(argv, 0, b"a\r\nb \n", b"")

        with mock.patch.object(reconcile.subprocess, "run", run):
            self.assertEqual(reconcile.git_output(["rev-parse", "HEAD"]), "a\r\nb ")

    def test_the_inputs_are_the_stack_its_lock_and_the_allowlist(self):
        self.assertTrue(all(reconcile.is_fleet_input("bench/tf/fleet/" + n) for n in ("main.tf", "defects-b.tf", ".terraform.lock.hcl", "reconcile-allow.json")))
        self.assertFalse(any(reconcile.is_fleet_input("bench/tf/fleet/" + n) for n in ("README.md", "fixtures.json", "notes.txt", "reconcile-allow.json.bak")))


class MainMovedTest(unittest.TestCase):
    """A run applies the tree it started with, and stops when main's fleet tree is no longer that one."""

    def _git(self, trees):
        calls = []

        def git(args):
            calls.append(list(args))
            if args[:1] == ["fetch"]:
                return ""
            if args == LS_TREE_FETCHED:
                return trees.pop(0) if len(trees) > 1 else trees[0]
            if args == LS_TREE_HEAD:
                return FLEET_A
            if args[:1] == ["rev-parse"] and args[1] == "HEAD":
                return "commit-111"
            raise AssertionError(args)

        git.calls = calls
        return git

    def test_the_run_stops_when_the_fleet_tree_on_main_moves(self):
        git = self._git([FLEET_A, FLEET_B])
        boskos = _Boskos(free=[P7, P8])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        with mock.patch.object(reconcile, "git_output", git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(reconcile, "MAIN_CHECK_INTERVAL_SECONDS", 0):
            run = reconcile.Run(main_ref="origin/main")
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=run)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_NOT_REACHED)
        self.assertIn(TREE_B, outcomes[P8][1])
        self.assertIn(["fetch", "--quiet", "origin", "main"], git.calls)
        self.assertFalse(any("--depth" in arg for call in git.calls for arg in call), "a depth-limited fetch would mark a full clone shallow")
        self.assertEqual(boskos.acquired, [P7])

    def test_a_fetch_that_fails_is_a_warning_not_a_stop(self):
        boskos = _Boskos(free=[P7, P8])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        stderr = io.StringIO()
        with mock.patch.object(reconcile, "git_output", _git_whose_fetch_fails), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(reconcile, "MAIN_CHECK_INTERVAL_SECONDS", 0), mock.patch("sys.stderr", stderr):
            run = reconcile.Run(main_ref="origin/main")
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=run)
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_APPLIED})
        self.assertIn("could not resolve host", stderr.getvalue())
        # The report says the check could not run, since the guard was off.
        self.assertIn("could not resolve host", run.main_check_error)
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            reconcile.write_report(str(report), argparse.Namespace(project=None, drifted=False, dry_run=False), {}, 0, None, 0, run)
            doc = json.loads(report.read_text())
        self.assertEqual((doc["main_ref"], "could not resolve host" in doc["main_check_error"]), ("origin/main", True))

    def test_a_main_that_lost_its_stack_mid_run_stops_the_run(self):
        # The fetch answered and the tree holds no stack: main moved to a
        # state this run must not apply over. A stop, as the old tree compare
        # gave, not a "could not read main" the walk goes on under.
        git = self._git([FLEET_A, _fleet_listing(**FLEET_DOCS)])
        boskos = _Boskos(free=[P7, P8])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        with mock.patch.object(reconcile, "git_output", git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(reconcile, "MAIN_CHECK_INTERVAL_SECONDS", 0):
            run = reconcile.Run(main_ref="origin/main")
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=run)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_NOT_REACHED)
        self.assertIn("no longer holds the stack", outcomes[P8][1])
        self.assertIn(TREE_A, outcomes[P8][1], "names the tree this run applies")
        self.assertNotIn("wrong ref", outcomes[P8][1], "the first check's hint does not belong on a legitimate move")
        self.assertTrue(run.main_moved)
        self.assertIsNone(run.main_check_error, "a definite reading, not a failed one")

    def test_a_docs_only_change_on_main_does_not_stop_the_run(self):
        # README.md and fixtures.json sit beside the stack and tofu never reads
        # them: a merge touching only them changes nothing a run applies, so it
        # is not "main moved" and the pass goes on.
        git = self._git([FLEET_A, FLEET_A_DOCS_MOVED])
        boskos = _Boskos(free=[P7, P8])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
        with mock.patch.object(reconcile, "git_output", git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(reconcile, "MAIN_CHECK_INTERVAL_SECONDS", 0):
            run = reconcile.Run(main_ref="origin/main")
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=run)
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_APPLIED})
        self.assertFalse(run.main_moved)

    def test_without_a_main_ref_git_is_never_fetched(self):
        git = self._git([FLEET_A])
        boskos = _Boskos(free=[P7])
        with mock.patch.object(reconcile, "git_output", git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known={P7}, run=reconcile.Run())
        self.assertFalse(any(c[:1] == ["fetch"] for c in git.calls))


class ConvergedTest(unittest.TestCase):
    """A plan whose only change is seeded-b's exclusion re-stamp is `converged`, decided on the changed fields, not the address."""

    def test_a_restamp_only_plan_is_applied_and_reported_converged(self):
        tofu = _Tofu({P7: RESTAMP_ONLY})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu)
        self.assertEqual(outcome, reconcile.OUTCOME_CONVERGED)
        self.assertIn("re-stamp", detail)
        self.assertEqual(tofu.verbs(), ["init", "plan", "show", "apply"], "the re-stamp is still applied")

    def test_a_restamp_with_a_version_change_on_the_same_address_is_applied_not_converged(self):
        outcome, _ = reconcile.reconcile_project(P7, runner=_Tofu({P7: RESTAMP_AND_UPGRADE}))
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)

    def test_a_restamp_shaped_change_on_another_address_is_applied(self):
        outcome, _ = reconcile.reconcile_project(P7, runner=_Tofu({P7: RESTAMP_ELSEWHERE}))
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)

    def test_an_unknown_after_value_counts_as_a_changed_field(self):
        outcome, _ = reconcile.reconcile_project(P7, runner=_Tofu({P7: RESTAMP_UNKNOWN_FIELD}))
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)

    def test_a_restamp_beside_any_other_change_is_applied(self):
        outcome, _ = reconcile.reconcile_project(P7, runner=_Tofu({P7: RESTAMP_PLUS_CREATE}))
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)

    def test_an_update_without_before_and_after_is_applied(self):
        outcome, _ = reconcile.reconcile_project(P7, runner=_Tofu({P7: UPDATE_ONLY}))
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)

    def test_a_dry_run_of_a_restamp_says_so_and_applies_nothing(self):
        tofu = _Tofu({P7: RESTAMP_ONLY})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu, dry_run=True)
        self.assertEqual(outcome, reconcile.OUTCOME_PLANNED)
        self.assertIn("re-stamp", detail)
        self.assertNotIn("apply", tofu.verbs())

    def test_converged_is_not_a_failure_and_is_counted(self):
        self.assertNotIn(reconcile.OUTCOME_CONVERGED, reconcile.FAILING_OUTCOMES)
        self.assertNotIn(reconcile.OUTCOME_NOT_REACHED, reconcile.FAILING_OUTCOMES)
        boskos = _Boskos(free=[P7])
        stdout = io.StringIO()
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", stdout):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: RESTAMP_ONLY}), known={P7}, run=reconcile.Run())
            failing = reconcile.report(outcomes)
        self.assertEqual(failing, [])
        self.assertIn("1 converged", stdout.getvalue())


class AllowlistTest(unittest.TestCase):
    """What a re-apply may delete or replace is declared in the fleet directory, not in this script."""

    def test_the_committed_allowlist_carries_its_six_standing_entries(self):
        # The no-surge pool's replace on a minor roll, the surge-quota pool's on any pin move, the scaled-zero
        # gateway fixture's status writer, replaced when its Gateway or route
        # is, seeded-a's ConfigConnector writer, replaced when its script,
        # its object or the cluster changes, or after a failed run tainted it,
        # and the orphaned snapshots' planter, replaced when its script or a
        # name changes, when its plan-time probe reads a snapshot missing or
        # the source disk back, or after a failed run tainted it; and the
        # seeded-post-merge RepoSync's writer, replaced as the ConfigConnector one is.
        entries = reconcile.load_allowlist(reconcile.ALLOWLIST_FILE)
        standing = [e for e in entries if e.standing]
        self.assertEqual(
            [e.address for e in standing],
            ["google_container_node_pool.no_surge_pool", "google_container_node_pool.surge_quota_pool", "terraform_data.scaled_zero_status", "terraform_data.config_connector", "terraform_data.orphan_snapshots", "terraform_data.post_merge_repo_sync"],
        )
        self.assertTrue(all(e.why for e in entries), "every entry says why")
        self.assertFalse(hasattr(reconcile, "REPLACE_ALLOWED_ADDRESSES"), "one list, in the file")

    def test_a_delete_on_a_listed_address_is_applied_and_counted(self):
        allow = _allow([("google_compute_disk.orphan", "revert of the cost fixture", False)])
        tofu = _Tofu({P7: DELETE})
        outcome, detail = reconcile.reconcile_project(P7, runner=tofu, allow=allow)
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)
        self.assertEqual(detail, "0 to add, 0 to change, 0 to replace, 1 to destroy, 0 refused")
        self.assertIn("apply", tofu.verbs())

    def test_a_delete_on_an_unlisted_address_is_still_refused(self):
        allow = _allow([("google_compute_disk.other", "something else", False)])
        outcome, detail = reconcile.reconcile_project(P7, runner=_Tofu({P7: DELETE}), allow=allow)
        self.assertEqual(outcome, reconcile.OUTCOME_REFUSED)
        self.assertIn("delete google_compute_disk.orphan", detail)

    def test_an_entry_without_an_index_covers_every_instance_of_the_resource(self):
        # tofu prints each instance of a count or for_each resource with its
        # index; the natural entry names the resource, and covers them all.
        instances = _plan((["delete"], "google_compute_disk.orphan_pd[0]"), (["delete"], "google_compute_disk.orphan_pd[1]"), (["delete"], 'kubernetes_network_policy_v1.default_deny["headroom"]'))
        allow = _allow([("google_compute_disk.orphan_pd", "revert", False), ("kubernetes_network_policy_v1.default_deny", "revert", False)])
        extras = {}
        outcome, detail = reconcile.reconcile_project(P7, runner=_Tofu({P7: instances}), allow=allow, extras=extras)
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)
        self.assertEqual(detail, "0 to add, 0 to change, 0 to replace, 3 to destroy, 0 refused")
        self.assertEqual(extras["allowlist_unused"], [], "an entry an instance needed is not unused")

    def test_an_indexed_entry_covers_that_instance_alone_and_a_prefix_is_not_a_match(self):
        instances = _plan((["delete"], "google_compute_disk.orphan_pd[0]"), (["delete"], "google_compute_disk.orphan_pd[1]"), (["delete"], "kubernetes_namespace_v1.seeded_headroom"))
        allow = _allow([("google_compute_disk.orphan_pd[0]", "revert", False), ("kubernetes_namespace_v1.seeded", "another", False)])
        outcome, detail = reconcile.reconcile_project(P7, runner=_Tofu({P7: instances}), allow=allow)
        self.assertEqual(outcome, reconcile.OUTCOME_REFUSED)
        self.assertIn("delete google_compute_disk.orphan_pd[1]", detail)
        self.assertIn("delete kubernetes_namespace_v1.seeded_headroom", detail)
        self.assertNotIn("orphan_pd[0]", detail)

    def test_a_replace_on_a_listed_address_is_applied(self):
        allow = _allow([("google_container_node_pool.seeded_a_idle", "one-time rebuild", False)])
        outcome, _ = reconcile.reconcile_project(P7, runner=_Tofu({P7: REPLACE}), allow=allow)
        self.assertEqual(outcome, reconcile.OUTCOME_APPLIED)

    def test_a_forget_is_refused_even_when_listed(self):
        allow = _allow([("google_compute_disk.orphan", "x", False)])
        outcome, _ = reconcile.reconcile_project(P7, runner=_Tofu({P7: FORGET}), allow=allow)
        self.assertEqual(outcome, reconcile.OUTCOME_REFUSED)

    def test_an_entry_the_plan_did_not_need_is_reported_unused_and_a_standing_one_is_not(self):
        allow = _allow([("google_compute_disk.gone", "an old revert", False), ("google_container_node_pool.no_surge_pool", "minor roll", True)])
        boskos = _Boskos(free=[P7])
        run = reconcile.Run(allow=allow)
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known={P7}, run=run)
        self.assertEqual(run.extras[P7]["allowlist_unused"], ["google_compute_disk.gone"])

    def test_an_entry_the_plan_used_is_not_reported(self):
        allow = _allow([("google_compute_disk.orphan", "revert", False)])
        boskos = _Boskos(free=[P7])
        run = reconcile.Run(allow=allow)
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: DELETE}), known={P7}, run=run)
        self.assertEqual(run.extras[P7]["allowlist_unused"], [])

    def test_a_malformed_allowlist_is_refused_before_anything_is_leased(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "allow.json"
            for bad in ('{"address": "x"}', '[{"address": "x"}]', '[{"why": "no address"}]', "not json"):
                path.write_text(bad)
                with self.assertRaises(reconcile.ReconcileError, msg=bad):
                    reconcile.load_allowlist(path)
            # `standing` decides whether an entry is ever reported unused, so a
            # string "false" (truthy) must be refused, not read as permanent;
            # an address that is not a resource address can never match; an
            # unknown key is a typo of one of the three.
            for bad in ('[{"address": "google_compute_disk.orphan", "why": "x", "standing": "false"}]', '[{"address": "not an address", "why": "x"}]', '[{"address": "google_compute_disk.orphan", "why": "x", "permanent": true}]'):
                path.write_text(bad)
                with self.assertRaises(reconcile.ReconcileError, msg=bad):
                    reconcile.load_allowlist(path)
            path.write_text(json.dumps([{"address": "google_compute_disk.orphan", "why": "revert"}, {"address": 'module.fleet.kubernetes_network_policy_v1.default_deny["token"]', "why": "revert", "standing": False}]))
            entries = reconcile.load_allowlist(path)
            self.assertEqual((entries[0].address, entries[0].why, entries[0].standing), ("google_compute_disk.orphan", "revert", False))
            self.assertEqual(entries[1].address, 'module.fleet.kubernetes_network_policy_v1.default_deny["token"]')

    def test_a_malformed_committed_allowlist_stops_the_run_before_the_first_lease(self):
        # The guard _start documents: the file is read whole first, so a bad
        # one is one error and zero leases, not 35 held projects each
        # failing at reconcile_project's own reload.
        boskos = _Boskos(free=[P7, P8])
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            bad = pathlib.Path(tmp) / "reconcile-allow.json"
            bad.write_text("not json")
            with mock.patch.object(reconcile, "ALLOWLIST_FILE", bad), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
                reconcile, "tofu_runner", _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY})
            ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: set(KNOWN)), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", stderr):
                rc = reconcile.main(["--all", "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
        self.assertEqual(rc, reconcile.EXIT_FAILED)
        self.assertEqual(boskos.acquired, [])
        self.assertIn(str(bad), stderr.getvalue())

    def test_a_project_that_failed_before_its_plan_was_read_reports_no_allowlist_verdict(self):
        allow = _allow([("google_compute_disk.gone", "old revert", False)])
        boskos = _Boskos(free=[P7])
        run = reconcile.Run(allow=allow)
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({}, fail={"init": "backend: bucket not found"}), known={P7}, run=run)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_FAILED)
        self.assertNotIn("allowlist_unused", run.extras[P7], "a plan that was not read says nothing about the allowlist")

    def test_a_missing_committed_allowlist_means_nothing_may_be_destroyed(self):
        # The default path only: there is no flag to point the run at another
        # file, so the committed, reviewed list is the one every run reads.
        self.assertEqual(reconcile.load_allowlist(pathlib.Path("/nonexistent/allow.json")), [])
        with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()), mock.patch.object(reconcile.signal, "signal"):
            reconcile.main(["--all", "--allowlist", "/tmp/x.json"])

    def test_an_index_is_only_what_tofu_prints(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "allow.json"
            for bad in ("google_container_node_pool.no_surge_pool[ 0 ]", 'kubernetes_network_policy_v1.default_deny[ "headroom" ]', "kubernetes_network_policy_v1.default_deny['headroom']", "google_compute_disk.orphan_pd[01]", "google_compute_disk.orphan_pd[\u0661]"):
                path.write_text(json.dumps([{"address": bad, "why": "x"}]))
                with self.assertRaises(reconcile.ReconcileError, msg=bad):
                    reconcile.load_allowlist(path)
            path.write_text(json.dumps([{"address": "google_container_node_pool.no_surge_pool[0]", "why": "x"}, {"address": 'kubernetes_network_policy_v1.default_deny["headroom"]', "why": "x"}, {"address": "google_compute_disk.orphan_pd[10]", "why": "x"}]))
            self.assertEqual(len(reconcile.load_allowlist(path)), 3)

    def test_an_address_with_a_trailing_newline_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "allow.json"
            path.write_text(json.dumps([{"address": "google_container_node_pool.no_surge_pool\n", "why": "x", "standing": True}]))
            with self.assertRaises(reconcile.ReconcileError):
                reconcile.load_allowlist(path)


class ReportFieldsTest(unittest.TestCase):
    """The report says what was applied, where, when, from which commit; each project keeps a marker in its state bucket."""

    def _git(self, args):
        if args == ["rev-parse", "HEAD"]:
            return "commit-111"
        if args == LS_TREE_HEAD:
            return FLEET_A
        raise AssertionError(args)

    def test_provenance_names_what_git_could_not_answer(self):
        # Each read fails on its own: the other value is still carried, and
        # the warning names the one that is missing.
        def failing(which):
            def git(args):
                if args[:1] == [which]:
                    raise reconcile.ReconcileError("git %s: boom" % which)
                return FLEET_A if args[:1] == ["ls-tree"] else "commit-111"
            return git

        for which, expected, missing in (("ls-tree", ("commit-111", None), "fleet tree"), ("rev-parse", (None, TREE_A), "commit")):
            stderr = io.StringIO()
            with mock.patch.object(reconcile, "git_output", failing(which)), mock.patch("sys.stderr", stderr):
                self.assertEqual(reconcile._provenance(), expected, which)
            self.assertIn("carry no %s" % missing, stderr.getvalue())

    def test_the_report_carries_the_commit_the_tree_the_times_and_the_visited_count(self):
        boskos = _Boskos(free=[P7])
        published = []
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            with mock.patch.object(reconcile, "git_output", self._git), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(
                reconcile, "tofu_runner", _Tofu({P7: UPDATE_ONLY})
            ), mock.patch.object(reconcile, "publish_applied", lambda *a, **k: published.append(a) or None), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(
                reconcile, "pool_projects", lambda *a, **k: set(KNOWN)
            ), mock.patch.object(reconcile, "load_allowlist", lambda path: _allow([("google_compute_disk.gone", "an old revert", False)])), mock.patch(
                "sys.stdout", io.StringIO()
            ), mock.patch("sys.stderr", io.StringIO()), mock.patch.dict(os.environ, {"BUILD_ID": "123", "JOB_NAME": "post-x"}):
                rc = reconcile.main(["--all", "--workers", "1", "--report", str(report), "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
            doc = json.loads(report.read_text())
        self.assertEqual(rc, reconcile.EXIT_OK)
        self.assertEqual((doc["commit"], doc["fleet_tree"], doc["workers"], doc["build"], doc["job"]), ("commit-111", TREE_A, 1, "123", "post-x"))
        self.assertEqual((doc["visited"], doc["mapped"]), (1, 2))
        # No budget was given, so the busy project is busy, as a hand run reports it.
        self.assertEqual(doc["outcomes"][P8]["outcome"], reconcile.OUTCOME_BUSY)
        entry = doc["outcomes"][P7]
        self.assertTrue(entry["started_at"].endswith("Z") and entry["finished_at"] >= entry["started_at"])
        # The test's own list, not the committed file: a revert's entry in
        # that file must not red this test.
        self.assertEqual(entry["allowlist_unused"], ["google_compute_disk.gone"])
        self.assertEqual(doc["summary"][reconcile.OUTCOME_BUSY], 1)
        self.assertEqual(len(published), 1)

    def test_an_applied_project_gets_a_marker_in_its_state_bucket(self):
        copies = []

        def gcloud(argv, **kw):
            copies.append((list(argv), kw.get("input")))
            return subprocess.CompletedProcess(argv, 0, "", "")

        run = reconcile.Run(commit="commit-111", fleet_tree="tree-aaa", build="123", job="post-x")
        with mock.patch.object(reconcile, "gcloud_runner", gcloud):
            warning = reconcile.publish_applied(P7, reconcile.OUTCOME_APPLIED, run)
        self.assertIsNone(warning)
        self.assertEqual(len(copies), 1)
        argv, stdin = copies[0]
        self.assertEqual(argv, ["gcloud", "storage", "cp", "-", f"gs://{P7}-tf-state/seeded-fleet/applied.json"])
        body = json.loads(stdin)
        self.assertEqual((body["commit"], body["fleet_tree"], body["build"], body["job"], body["outcome"]), ("commit-111", "tree-aaa", "123", "post-x", "applied"))
        self.assertTrue(body["finished_at"].endswith("Z"))

    def test_a_termination_during_the_marker_write_keeps_the_applied_project_on_the_record(self):
        def gcloud(argv, **kw):
            raise boskos_pool.Terminated("signal 15")

        boskos = _Boskos(free=[P7, P8])
        run = reconcile.Run(commit="c", fleet_tree="t", publish=True)
        outcomes = {}
        with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY}), known=KNOWN, run=run, outcomes=outcomes)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED, "the apply happened; the marker did not")
        self.assertIn("applied.json not written", outcomes[P7][1])
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_NOT_REACHED)
        self.assertEqual(boskos.released, [P7])

    def test_a_failed_marker_write_is_a_warning_on_the_outcome_not_a_failure(self):
        def gcloud(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, "", "AccessDeniedException: 403")

        boskos = _Boskos(free=[P7])
        run = reconcile.Run(commit="c", fleet_tree="t", publish=True)
        with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known={P7}, run=run)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertIn("applied.json", outcomes[P7][1])
        self.assertIn("403", outcomes[P7][1])

    def test_no_marker_is_written_on_a_dry_run_or_a_refusal(self):
        copies = []

        def gcloud(argv, **kw):
            copies.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        # The unchanged leg is the one the dry-run conjunct decides: planned
        # is not an at-tree outcome, so without it the guard never reads dry_run.
        for tofu, dry in ((_Tofu({P7: UPDATE_ONLY}), True), (_Tofu({}, plan_exit={P7: reconcile.PLAN_NO_CHANGES}), True), (_Tofu({P7: REPLACE}), False)):
            boskos = _Boskos(free=[P7])
            with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, dry_run=dry, run=reconcile.Run(commit="c", fleet_tree="t", publish=True))
        self.assertEqual(copies, [])

    def test_a_converged_or_unchanged_project_gets_the_marker_too(self):
        # The daily's usual outcomes once the stack is at main: the marker is
        # the record of which commit each project is at, applied or not.
        copies = []

        def gcloud(argv, **kw):
            copies.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        for tofu, expected in ((_Tofu({P7: RESTAMP_ONLY}), reconcile.OUTCOME_CONVERGED), (_Tofu({}, plan_exit={P7: reconcile.PLAN_NO_CHANGES}), reconcile.OUTCOME_UNCHANGED)):
            boskos = _Boskos(free=[P7])
            with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
                outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, run=reconcile.Run(commit="c", fleet_tree="t", publish=True))
            self.assertEqual(outcomes[P7][0], expected)
        self.assertEqual(len(copies), 2, copies)
        self.assertTrue(all(any(str(arg).endswith("/applied.json") for arg in argv) for argv in copies), copies)


def _state(*resources):
    """`tofu show -json` state output holding these (address, values) pairs."""
    return json.dumps({"values": {"root_module": {"resources": [
        {"address": address, "mode": "managed", "type": address.split(".")[0], "name": address.split(".")[1], "values": values}
        for address, values in resources
    ]}}})


STARTUP_FAIL_STATE = _state(
    ("google_compute_instance.world_open", {"name": "world-open-seeded", "zone": "us-central1-a"}),
    ("google_compute_instance.startup_fail", {"name": "startup-fail-seeded", "zone": "us-central1-a"}),
)


class FixtureRefreshTest(unittest.TestCase):
    """After a project is at the tree, the run resets the startup-fail VM so the
    guest prints its failure line again; the serial buffer the GCE audit reads
    rotates the line out within weeks. Only the one instance the state records
    at that address is reset, and a failed reset never fails the project."""

    def _reconcile(self, tofu, gcloud, dry_run=False, refresh=True):
        boskos = _Boskos(free=[P7])
        run = reconcile.Run(commit="c", fleet_tree="t", refresh_fixtures=refresh)
        with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, dry_run=dry_run, run=run)
        return outcomes, run

    def _gcloud(self, calls, rc=0, stderr=""):
        def gcloud(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, rc, "", stderr)
        return gcloud

    def test_each_at_tree_outcome_resets_exactly_the_startup_fail_vm(self):
        for tofu, expected in (
            (_Tofu({P7: UPDATE_ONLY}, states={P7: STARTUP_FAIL_STATE}), reconcile.OUTCOME_APPLIED),
            (_Tofu({P7: RESTAMP_ONLY}, states={P7: STARTUP_FAIL_STATE}), reconcile.OUTCOME_CONVERGED),
            (_Tofu({}, plan_exit={P7: reconcile.PLAN_NO_CHANGES}, states={P7: STARTUP_FAIL_STATE}), reconcile.OUTCOME_UNCHANGED),
        ):
            with self.subTest(expected):
                calls = []
                outcomes, run = self._reconcile(tofu, self._gcloud(calls))
                self.assertEqual(outcomes[P7][0], expected)
                self.assertEqual(calls, [["gcloud", "compute", "instances", "reset", "startup-fail-seeded", "--zone=us-central1-a", "--project=%s" % P7, "--quiet"]])
                self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_REFRESH], {"instance": "startup-fail-seeded", "zone": "us-central1-a", "result": "reset"})
                self.assertNotIn("not reset", outcomes[P7][1])
                self.assertEqual(tofu.verbs()[:3], ["init", "show", "plan"], "the state is read before the plan")

    def test_a_failed_reset_is_a_warning_not_a_failure(self):
        calls = []
        outcomes, run = self._reconcile(_Tofu({P7: UPDATE_ONLY}, states={P7: STARTUP_FAIL_STATE}), self._gcloud(calls, rc=1, stderr="ERROR: Required 'compute.instances.reset' permission"))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertIn("startup-fail VM not reset", outcomes[P7][1])
        self.assertIn("compute.instances.reset", outcomes[P7][1])
        self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_REFRESH]["result"], "failed")
        self.assertEqual(reconcile.report(outcomes), [], "the reset does not red the job")

    def test_a_state_without_the_vm_skips_the_reset(self):
        calls = []
        outcomes, run = self._reconcile(_Tofu({P7: UPDATE_ONLY}), self._gcloud(calls))
        self.assertEqual(calls, [])
        self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_REFRESH]["result"], "skipped")
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)

    def test_a_failed_state_read_is_a_warning_and_the_apply_still_runs(self):
        calls = []
        tofu = _Tofu({P7: UPDATE_ONLY}, states={P7: "not json"})
        outcomes, run = self._reconcile(tofu, self._gcloud(calls))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertIn("apply", tofu.verbs())
        self.assertEqual(calls, [])
        self.assertIn("startup-fail VM not reset", outcomes[P7][1])
        self.assertNotIn("not json", outcomes[P7][1])

    def test_a_failed_state_read_never_carries_the_state_into_a_message(self):
        """`tofu show -json` exits non-zero with the state on stdout and
        nothing on stderr: the state holds secrets, so no message names it."""
        secret = '{"values": {"password": "hunter2-very-secret"}}'

        class FailingShow(_Tofu):
            def __call__(self, argv, cwd=None, timeout=None, **kw):
                if argv[1] == "show" and "-no-color" in argv and "-json" in argv and len(argv) == 4:
                    self.calls.append(list(argv))
                    return subprocess.CompletedProcess(argv, 1, secret, "")
                return super().__call__(argv, cwd=cwd, timeout=timeout, **kw)

        calls = []
        tofu = FailingShow({P7: UPDATE_ONLY})
        outcomes, run = self._reconcile(tofu, self._gcloud(calls))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertNotIn("hunter2", outcomes[P7][1])
        self.assertNotIn("hunter2", json.dumps(run.extras[P7]))
        self.assertIn("startup-fail VM not reset", outcomes[P7][1])
        self.assertIn(reconcile.REASON_NO_STDERR, outcomes[P7][1])
        self.assertEqual(calls, [])

    def test_the_reset_address_is_a_single_instance_in_the_stack(self):
        """A renamed resource, or one made a list, would leave every state
        read with no instance at the address, and every reset skipped."""
        kind, name = reconcile.STARTUP_FAIL_ADDRESS.split(".")
        header = re.compile(r'^resource\s+"%s"\s+"%s"\s*\{' % (re.escape(kind), re.escape(name)), re.M)
        found = []
        for path in sorted(pathlib.Path(reconcile.FLEET_DIR).glob("*.tf")):
            text = path.read_text(encoding="utf-8")
            for match in header.finditer(text):
                # The block's top-level body, up to the closing brace at
                # column 0.
                body = text[match.end():].split("\n}", 1)[0]
                found.append(body)
        self.assertEqual(len(found), 1, found)
        self.assertNotRegex(found[0], r"(?m)^\s*(count|for_each)\s*=")

    def test_a_state_read_that_times_out_or_cannot_start_is_a_warning(self):
        for failure in (subprocess.TimeoutExpired(["tofu", "show"], 5), OSError("tofu: not found")):
            with self.subTest(type(failure).__name__):
                calls = []
                tofu = _Tofu({P7: UPDATE_ONLY}, states={P7: failure})
                outcomes, run = self._reconcile(tofu, self._gcloud(calls))
                self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
                self.assertIn("apply", tofu.verbs())
                self.assertEqual(calls, [])
                self.assertIn("startup-fail VM not reset", outcomes[P7][1])
                self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_REFRESH]["result"], "failed")

    def test_a_name_or_zone_with_a_trailing_newline_is_never_put_on_a_command_line(self):
        for values in (
            {"name": "startup-fail-seeded", "zone": "us-central1-a\n"},
            {"name": "startup-fail-seeded\n", "zone": "us-central1-a"},
        ):
            with self.subTest(values):
                calls = []
                state = _state(("google_compute_instance.startup_fail", values))
                outcomes, _ = self._reconcile(_Tofu({P7: UPDATE_ONLY}, states={P7: state}), self._gcloud(calls))
                self.assertEqual(calls, [])
                self.assertIn("startup-fail VM not reset", outcomes[P7][1])

    def test_a_name_or_zone_outside_the_shape_is_never_put_on_a_command_line(self):
        for values in (
            {"name": "seeded-a", "zone": "us-central1-a"},
            {"name": "startup-fail-seeded --project=other", "zone": "us-central1-a"},
            {"name": "startup-fail-seeded", "zone": "--zone=x"},
        ):
            with self.subTest(values):
                calls = []
                outcomes, _ = self._reconcile(_Tofu({P7: UPDATE_ONLY}, states={P7: _state(("google_compute_instance.startup_fail", values))}), self._gcloud(calls))
                self.assertEqual(calls, [])
                self.assertIn("startup-fail VM not reset", outcomes[P7][1])

    def test_a_refusal_or_a_failure_still_resets_the_vm(self):
        """The plan outcome does not decide the reset: a refused or failed
        plan leaves the VM as it was, and its console still rotates."""
        for tofu, expected in (
            (_Tofu({P7: REPLACE}, states={P7: STARTUP_FAIL_STATE}), reconcile.OUTCOME_REFUSED),
            (_Tofu({P7: UPDATE_ONLY}, fail={"apply": "boom"}, states={P7: STARTUP_FAIL_STATE}), reconcile.OUTCOME_FAILED),
        ):
            with self.subTest(expected):
                calls = []
                outcomes, run = self._reconcile(tofu, self._gcloud(calls))
                self.assertEqual(outcomes[P7][0], expected)
                self.assertEqual(calls, [["gcloud", "compute", "instances", "reset", "startup-fail-seeded", "--zone=us-central1-a", "--project=%s" % P7, "--quiet"]])
                self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_REFRESH]["result"], "reset")

    def test_no_reset_on_a_dry_run_or_with_refresh_off(self):
        for tofu, dry, refresh in (
            (_Tofu({P7: UPDATE_ONLY}, states={P7: STARTUP_FAIL_STATE}), True, True),
            (_Tofu({P7: UPDATE_ONLY}, states={P7: STARTUP_FAIL_STATE}), False, False),
        ):
            with self.subTest(dry=dry, refresh=refresh):
                calls = []
                _, run = self._reconcile(tofu, self._gcloud(calls), dry_run=dry, refresh=refresh)
                self.assertEqual(calls, [])
                self.assertNotIn(reconcile.REPORT_KEY_REFRESH, run.extras.get(P7, {}))
        # A dry run and refresh off do not read the state either.
        tofu = _Tofu({P7: UPDATE_ONLY})
        self._reconcile(tofu, self._gcloud([]), dry_run=True)
        self.assertEqual(tofu.verbs(), ["init", "plan", "show"])

    def test_a_termination_during_the_reset_keeps_the_applied_project_on_the_record(self):
        def gcloud(argv, **kw):
            raise boskos_pool.Terminated("signal 15")

        boskos = _Boskos(free=[P7])
        run = reconcile.Run(commit="c", fleet_tree="t", refresh_fixtures=True)
        outcomes = {}
        with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}, states={P7: STARTUP_FAIL_STATE}), known={P7}, run=run, outcomes=outcomes)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertIn("terminated during the reset", outcomes[P7][1])
        self.assertEqual(boskos.released, [P7])

    def test_no_reset_starts_once_a_termination_is_under_way(self):
        """A worker that finishes its apply after the main thread forwarded a
        termination releases its project; a reset would only hold the drain."""
        calls = []
        with mock.patch.object(reconcile, "terminating", lambda: True), mock.patch.object(reconcile, "_tofu", lambda args, *a, **k: subprocess.CompletedProcess(args, 0, STARTUP_FAIL_STATE, "")):
            run = reconcile.Run(commit="c", fleet_tree="t", refresh_fixtures=True)
            outcomes = {}
            extras = {reconcile.EXTRA_STARTUP_FAIL_INSTANCE: ("startup-fail-seeded", "us-central1-a")}
            with mock.patch.object(reconcile, "gcloud_runner", self._gcloud(calls)), mock.patch.object(
                reconcile, "reconcile_project", lambda *a, **k: (k["extras"].update(extras), (reconcile.OUTCOME_APPLIED, "summary"))[1]
            ), mock.patch("sys.stdout", io.StringIO()):
                reconcile._record(P7, outcomes, None, False, run)
        self.assertEqual(calls, [])
        self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_REFRESH]["result"], "skipped")
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)

    def test_a_reset_in_flight_fits_inside_the_drain(self):
        """A reset started just before a termination runs to its timeout; the
        drain must outlast it with room left for the release."""
        self.assertLessEqual(
            reconcile.RESET_TIMEOUT_SECONDS + reconcile.WORKER_DRAIN_MARGIN_SECONDS,
            reconcile.WORKER_DRAIN_SECONDS,
        )

    def test_main_refreshes_by_default_and_the_flag_turns_it_off(self):
        captured = []
        real_run = reconcile.Run

        def spy(*args, **kwargs):
            run = real_run(*args, **kwargs)
            captured.append(run.refresh_fixtures)
            return run

        for argv, expected in ((["--project", P7, "--no-lease", "--dry-run"], True), (["--project", P7, "--no-lease", "--dry-run", "--no-fixture-refresh"], False)):
            with mock.patch.object(reconcile, "Run", spy), mock.patch.object(reconcile, "_provenance", lambda: ("c", "t")), mock.patch.object(
                reconcile, "tofu_runner", _Tofu({P7: UPDATE_ONLY})
            ), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(reconcile, "pool_projects", lambda *a, **k: set(KNOWN)), mock.patch(
                "sys.stdout", io.StringIO()
            ), mock.patch("sys.stderr", io.StringIO()):
                reconcile.main(argv + ["--boskos-server", BOSKOS])
            self.assertEqual(captured[-1], expected)

    def test_the_state_is_never_quoted_in_an_error(self):
        secret = "PRIVATE-KEY-MATERIAL"
        with self.assertRaises(reconcile.ReconcileError) as caught:
            reconcile.startup_fail_instance('{"values": "' + secret)
        self.assertNotIn(secret, str(caught.exception))


PLATFORM_MEMBER = reconcile.pool_requirements.PLATFORM_GSA_MEMBER_TEMPLATE.format(project_id=P7)
CALENDAR_ROLE = reconcile.pool_requirements.PLATFORM_GSA_CALENDAR_MODE_ROLE_TEMPLATE.format(project_id=P7)
CALENDAR_ROLE_ID = reconcile.pool_requirements.PLATFORM_GSA_CALENDAR_MODE_ROLE_ID
SERVICES_LIST = ["gcloud", "services", "list", "--project=%s" % P7, "--enabled", "--format=value(config.name)"]
POLICY_READ = ["gcloud", "projects", "get-iam-policy", P7, "--format=json"]


def _bind(role):
    return ["gcloud", "projects", "add-iam-policy-binding", P7, "--member=%s" % PLATFORM_MEMBER, "--role=%s" % role, "--condition=None", "--quiet", "--format=none"]


def _policy(roles, conditional=()):
    bindings = [{"role": role, "members": ["user:someone@example.com", PLATFORM_MEMBER]} for role in sorted(roles)]
    bindings += [{"role": role, "members": [PLATFORM_MEMBER], "condition": {"title": "until"}} for role in conditional]
    return json.dumps({"bindings": bindings or [{"role": "roles/owner", "members": ["user:someone@example.com"]}]})


class _Project:
    """gcloud as one pool project answers it: the two reads the backfill makes,
    and every other call recorded as a write, failing where `fail` names a
    word of its command line."""

    def __init__(self, apis=None, roles=None, custom=True, conditional=(), fail=(), services_rc=0, policy_rc=0, services=None, policy=None):
        checker = reconcile.pool_requirements
        held = set(checker.PLATFORM_GSA_ROLES if roles is None else roles) | ({CALENDAR_ROLE} if custom else set())
        self.services = "\n".join(sorted(checker.REQUIRED_APIS if apis is None else apis)) + "\n" if services is None else services
        self.policy = _policy(held, conditional) if policy is None else policy
        self.fail, self.services_rc, self.policy_rc = fail, services_rc, policy_rc
        self.reads, self.writes = [], []

    def __call__(self, argv, **kw):
        argv = list(argv)
        if argv == SERVICES_LIST:
            self.reads.append(argv)
            return subprocess.CompletedProcess(argv, self.services_rc, self.services, "ERROR: services denied" if self.services_rc else "")
        if argv == POLICY_READ:
            self.reads.append(argv)
            return subprocess.CompletedProcess(argv, self.policy_rc, self.policy, "ERROR: policy denied" if self.policy_rc else "")
        self.writes.append(argv)
        if any(word in argv for word in self.fail):
            return subprocess.CompletedProcess(argv, 1, "", "ERROR: refused %s" % argv[3])
        return subprocess.CompletedProcess(argv, 0, "", "")


class RequirementsBackfillTest(unittest.TestCase):
    """Under the lease, after the plan, the run adds what the project lacks of
    the pool's requirement lists: required APIs, the platform GSA's roles, and the
    calendar-mode advice role. It only adds, a failure is a warning, and a
    read that answers nothing is not acted on."""

    def _reconcile(self, gcloud, tofu=None, dry_run=False, backfill=True):
        boskos = _Boskos(free=[P7])
        run = reconcile.Run(commit="c", fleet_tree="t", backfill=backfill)
        with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu or _Tofu({}, plan_exit={P7: reconcile.PLAN_NO_CHANGES}), known={P7}, dry_run=dry_run, run=run)
        return outcomes, run

    def test_a_project_holding_everything_is_read_and_not_written(self):
        project = _Project()
        outcomes, run = self._reconcile(project)
        self.assertEqual(project.reads, [SERVICES_LIST, POLICY_READ])
        self.assertEqual(project.writes, [])
        self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_BACKFILL], {"result": "none_missing"})
        self.assertEqual(outcomes[P7], (reconcile.OUTCOME_UNCHANGED, "nothing to apply"))

    def test_what_is_missing_is_added_and_nothing_else(self):
        checker = reconcile.pool_requirements
        project = _Project(
            apis=checker.REQUIRED_APIS - {"recommender.googleapis.com", "dns.googleapis.com"},
            roles=checker.PLATFORM_GSA_ROLES - {"roles/recommender.viewer"},
            custom=False,
        )
        outcomes, run = self._reconcile(project)
        scope = "--project=%s" % P7
        self.assertEqual(project.writes, [
            ["gcloud", "services", "enable", "dns.googleapis.com", "recommender.googleapis.com", scope],
            _bind("roles/recommender.viewer"),
            ["gcloud", "iam", "roles", "undelete", CALENDAR_ROLE_ID, scope],
            ["gcloud", "iam", "roles", "create", CALENDAR_ROLE_ID, scope, "--title=Calendar Mode Advice (read-only)", "--permissions=compute.advice.calendarMode", "--stage=GA", "--quiet"],
            ["gcloud", "iam", "roles", "update", CALENDAR_ROLE_ID, scope, "--stage=GA", "--permissions=compute.advice.calendarMode", "--quiet"],
            _bind(CALENDAR_ROLE),
        ])
        added = ["api:dns.googleapis.com", "api:recommender.googleapis.com", "role:roles/recommender.viewer", "role:%s" % CALENDAR_ROLE]
        self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_BACKFILL], {"result": "added", "added": added})
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_UNCHANGED)
        self.assertIn("requirements backfilled: %s" % ", ".join(added), outcomes[P7][1])
        self.assertEqual(reconcile.report(outcomes), [])

    def test_the_role_commands_match_the_verifiers_own_repair(self):
        """The calendar-mode role's commands are the verifier's repair as argv:
        every word of every command the backfill runs is in the repair text a
        person would paste, so a changed title, stage or permission moves both."""
        import verify_ci_pool_project as verifier  # on sys.path: the reconcile adds scripts/

        checker = reconcile.pool_requirements
        repair = verifier.REPAIR_CALENDAR_MODE_ROLE.format(
            title=checker.PLATFORM_GSA_CALENDAR_MODE_ROLE_TITLE, role_id=CALENDAR_ROLE_ID, project_id=P7,
            permission=checker.PLATFORM_GSA_CALENDAR_MODE_PERMISSION, member=PLATFORM_MEMBER, role=CALENDAR_ROLE,
        ).replace('"', "")
        project = _Project(custom=False)
        self._reconcile(project)
        unattended = {"--quiet", "--condition=None", "--format=none"}
        for argv in project.writes:
            self.assertIn(" ".join(argv[:4]), repair)
            for word in argv:
                if word not in unattended:
                    self.assertIn(word, repair, argv)
        self.assertEqual(len(project.writes), repair.count("gcloud ") - 1, "the repair's describe guard is the one command not run")

    def test_the_roles_soft_errors_do_not_stop_it_and_a_hard_one_does(self):
        tolerated = _Project(custom=False, fail=("undelete", "create"))
        outcomes, run = self._reconcile(tolerated)
        self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_BACKFILL], {"result": "added", "added": ["role:%s" % CALENDAR_ROLE]})
        self.assertEqual([argv[3] for argv in tolerated.writes], ["undelete", "create", "update", "add-iam-policy-binding"][:3] + [P7])

        stopped = _Project(custom=False, fail=("update",))
        outcomes, run = self._reconcile(stopped)
        field = run.extras[P7][reconcile.REPORT_KEY_BACKFILL]
        self.assertEqual((field["result"], field["added"], field["missing"]), ("failed", [], ["role:%s" % CALENDAR_ROLE]))
        self.assertNotIn(_bind(CALENDAR_ROLE), stopped.writes, "a role that could not be set is not bound")
        self.assertIn("requirements not backfilled: gcloud iam roles update", outcomes[P7][1])

        refused = _Project(custom=False, fail=("create", "update"))
        outcomes, run = self._reconcile(refused)
        detail = run.extras[P7][reconcile.REPORT_KEY_BACKFILL]["detail"]
        self.assertIn("gcloud iam roles update", detail)
        self.assertIn("(after gcloud iam roles create", detail, "the create's refusal is not hidden behind the update's")

    def test_a_failed_write_is_a_warning_that_names_what_is_left(self):
        checker = reconcile.pool_requirements
        project = _Project(roles=checker.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer", "roles/recommender.viewer"}, fail=("--role=roles/recommender.viewer",))
        outcomes, run = self._reconcile(project)
        field = run.extras[P7][reconcile.REPORT_KEY_BACKFILL]
        self.assertEqual(field["result"], "failed")
        self.assertEqual(field["added"], ["role:roles/gkehub.viewer"])
        self.assertEqual(field["missing"], ["role:roles/recommender.viewer"])
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_UNCHANGED)
        self.assertIn("requirements not backfilled", outcomes[P7][1])
        self.assertEqual(reconcile.report(outcomes), [], "the backfill does not red the job")

    def test_one_requirement_that_fails_does_not_stop_the_others(self):
        """A reconciler that may not enable an API still binds the roles: each
        requirement is tried, and the report says which were added and which not."""
        checker = reconcile.pool_requirements
        project = _Project(apis=checker.REQUIRED_APIS - {"dns.googleapis.com"}, roles=checker.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer"}, custom=False, fail=("enable",))
        outcomes, run = self._reconcile(project)
        field = run.extras[P7][reconcile.REPORT_KEY_BACKFILL]
        self.assertEqual(field["result"], "failed")
        self.assertEqual(field["added"], ["role:roles/gkehub.viewer", "role:%s" % CALENDAR_ROLE])
        self.assertEqual(field["missing"], ["api:dns.googleapis.com"])
        self.assertIn("gcloud services enable for api:dns.googleapis.com", field["detail"])
        self.assertIn(_bind("roles/gkehub.viewer"), project.writes)
        self.assertIn(_bind(CALENDAR_ROLE), project.writes)

        both = _Project(roles=checker.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer", "roles/recommender.viewer"}, fail=("--role=roles/gkehub.viewer", "--role=roles/recommender.viewer"))
        outcomes, run = self._reconcile(both)
        detail = run.extras[P7][reconcile.REPORT_KEY_BACKFILL]["detail"]
        self.assertIn("role:roles/gkehub.viewer", detail)
        self.assertIn("role:roles/recommender.viewer", detail)

    def test_every_gcloud_call_carries_the_ceiling(self):
        """A hung gcloud must end inside the drain: every read and write of the
        backfill is started with the per-command timeout."""
        project = _Project(apis=reconcile.pool_requirements.REQUIRED_APIS - {"dns.googleapis.com"}, custom=False)
        timeouts = []

        def gcloud(argv, **kw):
            timeouts.append(kw.get("timeout"))
            return project(argv, **kw)

        self._reconcile(gcloud)
        self.assertEqual(len(timeouts), len(project.reads) + len(project.writes))
        self.assertGreater(len(project.writes), 1)
        self.assertEqual(set(timeouts), {reconcile.BACKFILL_COMMAND_TIMEOUT_SECONDS})

    def test_a_read_that_fails_or_answers_nothing_writes_nothing(self):
        for project, said in (
            (_Project(services_rc=1), "enabled services not read: ERROR: services denied"),
            (_Project(policy_rc=1), "project IAM policy not read: ERROR: policy denied"),
            (_Project(services=""), "the enabled services read listed none"),
            (_Project(policy="{}"), "the project IAM policy read held no binding"),
            (_Project(policy="not json"), "project IAM policy not read"),
        ):
            with self.subTest(said):
                outcomes, run = self._reconcile(project)
                self.assertEqual(project.writes, [])
                self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_BACKFILL]["result"], "failed")
                self.assertIn(said, run.extras[P7][reconcile.REPORT_KEY_BACKFILL]["detail"])
                self.assertIn("requirements not backfilled", outcomes[P7][1])
                self.assertEqual(reconcile.report(outcomes), [])

    def test_a_role_another_member_holds_is_not_held(self):
        """Only the platform GSA's own bindings count: the same role bound to a
        runner or a person says nothing about the agent's account."""
        checker = reconcile.pool_requirements
        held = checker.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer"}
        policy = json.loads(_policy(held | {CALENDAR_ROLE}))
        policy["bindings"].append({"role": "roles/gkehub.viewer", "members": ["user:someone@example.com"]})
        project = _Project(policy=json.dumps(policy))
        self._reconcile(project)
        self.assertEqual(project.writes, [_bind("roles/gkehub.viewer")])

    def test_the_reason_is_gclouds_error_sentence_not_its_trailer(self):
        stderr = "ERROR: (gcloud.services.list) PERMISSION_DENIED: no serviceusage.services.list\n- '@type': type.googleapis.com/google.rpc.ErrorInfo\n  metadata:\n    error_info_id: %s\n" % ("x" * 900)

        def gcloud(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, "", stderr)

        outcomes, run = self._reconcile(gcloud)
        detail = run.extras[P7][reconcile.REPORT_KEY_BACKFILL]["detail"]
        self.assertIn("PERMISSION_DENIED: no serviceusage.services.list", detail)
        self.assertNotIn("error_info_id", detail)

    def test_a_termination_inside_the_roles_commands_stops_before_the_next(self):
        project = _Project(custom=False)
        state = {"terminating": False}

        def gcloud(argv, **kw):
            result = project(argv, **kw)
            if list(argv)[:4] == ["gcloud", "iam", "roles", "create"]:
                state["terminating"] = True
            return result

        with mock.patch.object(reconcile, "terminating", lambda: state["terminating"]), mock.patch.object(reconcile, "gcloud_runner", gcloud):
            field, note, warning = reconcile.backfill_requirements(P7)
        self.assertEqual([argv[3] for argv in project.writes], ["undelete", "create"])
        self.assertEqual((field["result"], field["added"]), ("failed", []))

    def test_a_conditional_binding_is_not_held(self):
        checker = reconcile.pool_requirements
        project = _Project(roles=checker.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer"}, conditional=("roles/gkehub.viewer",))
        self._reconcile(project)
        self.assertEqual(project.writes, [_bind("roles/gkehub.viewer")])

    def test_a_dry_run_names_what_is_missing_and_adds_nothing(self):
        checker = reconcile.pool_requirements
        project = _Project(apis=checker.REQUIRED_APIS - {"recommender.googleapis.com"}, custom=False)
        outcomes, run = self._reconcile(project, tofu=_Tofu({P7: UPDATE_ONLY}), dry_run=True)
        self.assertEqual(project.writes, [])
        missing = ["api:recommender.googleapis.com", "role:%s" % CALENDAR_ROLE]
        self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_BACKFILL], {"result": "planned", "missing": missing})
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_PLANNED)
        self.assertIn("requirements missing: %s" % ", ".join(missing), outcomes[P7][1])

    def test_it_runs_whatever_the_plan_outcome(self):
        project = _Project(roles=reconcile.pool_requirements.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer"})
        outcomes, run = self._reconcile(project, tofu=_Tofu({P7: DELETE}))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_REFUSED)
        self.assertEqual(project.writes, [_bind("roles/gkehub.viewer")])

    def test_off_reads_nothing(self):
        project = _Project(custom=False)
        outcomes, run = self._reconcile(project, backfill=False)
        self.assertEqual((project.reads, project.writes), ([], []))
        self.assertNotIn(reconcile.REPORT_KEY_BACKFILL, run.extras.get(P7, {}))

    def test_nothing_starts_once_a_termination_is_under_way(self):
        project = _Project(custom=False)
        with mock.patch.object(reconcile, "terminating", lambda: True), mock.patch.object(reconcile, "gcloud_runner", project):
            field, note, warning = reconcile.backfill_requirements(P7)
        self.assertEqual((project.reads, project.writes), ([], []))
        self.assertEqual((field["result"], note), ("skipped", None))

    def test_a_termination_during_the_first_read_stops_before_the_second(self):
        project = _Project(custom=False)
        state = {"terminating": False}

        def gcloud(argv, **kw):
            state["terminating"] = True
            return project(argv, **kw)

        with mock.patch.object(reconcile, "terminating", lambda: state["terminating"]), mock.patch.object(reconcile, "gcloud_runner", gcloud):
            field, note, warning = reconcile.backfill_requirements(P7)
        self.assertEqual((project.reads, project.writes), ([SERVICES_LIST], []))
        self.assertEqual(field["result"], "failed")

    def test_a_gcloud_that_hangs_or_cannot_start_is_a_warning(self):
        for raised in (subprocess.TimeoutExpired(["gcloud"], 120), FileNotFoundError("gcloud")):
            for when in ("read", "write"):
                with self.subTest(type(raised).__name__ + " on a " + when):
                    project = _Project(roles=reconcile.pool_requirements.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer"})

                    def gcloud(argv, raised=raised, when=when, project=project, **kw):
                        if (when == "read") == (list(argv) in (SERVICES_LIST, POLICY_READ)):
                            raise raised
                        return project(argv, **kw)

                    outcomes, run = self._reconcile(gcloud)
                    self.assertEqual(run.extras[P7][reconcile.REPORT_KEY_BACKFILL]["result"], "failed")
                    self.assertIn(type(raised).__name__, run.extras[P7][reconcile.REPORT_KEY_BACKFILL]["detail"])
                    self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_UNCHANGED)
                    self.assertEqual(reconcile.report(outcomes), [])

    def test_a_termination_between_commands_stops_before_the_next(self):
        checker = reconcile.pool_requirements
        project = _Project(roles=checker.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer", "roles/recommender.viewer"})
        state = {"terminating": False}

        def gcloud(argv, **kw):
            result = project(argv, **kw)
            if list(argv) == _bind("roles/gkehub.viewer"):
                state["terminating"] = True
            return result

        with mock.patch.object(reconcile, "terminating", lambda: state["terminating"]), mock.patch.object(reconcile, "gcloud_runner", gcloud):
            field, note, warning = reconcile.backfill_requirements(P7)
        self.assertEqual(project.writes, [_bind("roles/gkehub.viewer")])
        self.assertEqual((field["result"], field["added"], field["missing"]), ("failed", ["role:roles/gkehub.viewer"], ["role:roles/recommender.viewer"]))
        self.assertTrue(warning)

    def test_a_termination_during_a_command_keeps_the_project_on_the_record(self):
        def gcloud(argv, **kw):
            raise boskos_pool.Terminated("signal 15")

        boskos = _Boskos(free=[P7])
        run = reconcile.Run(commit="c", fleet_tree="t", backfill=True)
        outcomes = {}
        with mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known={P7}, run=run, outcomes=outcomes)
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertIn("terminated during the backfill", outcomes[P7][1])
        self.assertEqual(boskos.released, [P7])

    def test_a_command_in_flight_fits_inside_the_drain(self):
        self.assertLessEqual(reconcile.BACKFILL_COMMAND_TIMEOUT_SECONDS + reconcile.WORKER_DRAIN_MARGIN_SECONDS, reconcile.WORKER_DRAIN_SECONDS)

    def _main(self, argv, gcloud, free=(P7,)):
        captured = []
        real_run = reconcile.Run

        def spy(*args, **kwargs):
            run = real_run(*args, **kwargs)
            captured.append(run)
            return run

        with mock.patch.object(reconcile, "Run", spy), mock.patch.object(reconcile, "gcloud_runner", gcloud), mock.patch.object(reconcile, "_provenance", lambda: ("c", "t")), mock.patch.object(
            reconcile, "tofu_runner", _Tofu({}, plan_exit={P7: reconcile.PLAN_NO_CHANGES})
        ), mock.patch.object(boskos_pool.urllib.request, "urlopen", _Boskos(free=list(free))), mock.patch.object(reconcile.signal, "signal"), mock.patch.object(
            reconcile, "pool_projects", lambda *a, **k: {P7}
        ), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            reconcile.main(argv + ["--no-publish", "--no-fixture-refresh", "--boskos-server", BOSKOS, "--boskos-owner", OWNER])
        return captured[-1]

    def test_only_the_scheduled_pool_pass_backfills(self):
        """--all backfills unless told not to. A hand run on one project (a dev
        project, or a branch proved on a leased one) and a --drifted run never
        do: the lists are the pool's, read from main."""
        missing = reconcile.pool_requirements.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer"}
        scan = {"projects": {}}
        for argv, expected in (
            (["--all"], True),
            (["--all", "--no-requirements-backfill"], False),
            (["--project", P7], False),
            (["--project", P7, "--no-lease"], False),
            (["--drifted"], False),
        ):
            with self.subTest(" ".join(argv)):
                project = _Project(roles=missing)
                with mock.patch.object(reconcile, "load_fixture_state", lambda source, runner=None: scan):
                    run = self._main(argv, project)
                self.assertEqual(run.backfill, expected)
                self.assertEqual(project.writes, [_bind("roles/gkehub.viewer")] if expected else [])

    def test_the_report_carries_the_field(self):
        project = _Project(roles=reconcile.pool_requirements.PLATFORM_GSA_ROLES - {"roles/gkehub.viewer"})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "fleet-reconcile.json")
            self._main(["--all", "--report", path], project)
            doc = json.load(open(path))
        self.assertEqual(doc["outcomes"][P7][reconcile.REPORT_KEY_BACKFILL], {"result": "added", "added": ["role:roles/gkehub.viewer"]})


class WorkersTest(unittest.TestCase):
    """The pool pass: N projects at once, each under its own lease, the drain
    at the budget, the stray check, and a termination that still releases
    every project and interrupts every child once."""

    def test_two_workers_hold_two_projects_at_once(self):
        live, peak, lock = [0], [0], threading.Lock()

        def tofu(argv, **_):
            if argv[1] == "apply":
                with lock:
                    live[0] += 1
                    peak[0] = max(peak[0], live[0])
                time.sleep(0.3)
                with lock:
                    live[0] -= 1
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8])
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(workers=2))
        self.assertEqual(peak[0], 2, "both applies ran at the same time")
        self.assertEqual(sorted(boskos.released), [P7, P8])
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_APPLIED})

    def test_workers_never_share_a_tofu_data_dir_and_their_inits_do_not_overlap(self):
        # `init` records the backend it was given in the data dir, and `plan`
        # and `apply` read it back: two workers sharing bench/tf/fleet's
        # .terraform would bind one project's plan to the other's state. One
        # data dir per project, under its own temp dir; the providers come
        # from one cache per run, which only serialised inits may write.
        calls, inits, lock = [], [], threading.Lock()

        def tofu(argv, env=None, **_):
            env = env or {}
            with lock:
                calls.append((argv[1], env.get("TF_DATA_DIR"), env.get("TF_PLUGIN_CACHE_DIR")))
            if argv[1] == "init":
                started = time.monotonic()
                time.sleep(0.2)
                with lock:
                    inits.append((started, time.monotonic()))
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8])
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(workers=2))
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_APPLIED})
        self.assertEqual([verb for verb, *_ in calls].count("init"), 2)
        data_dirs = {data_dir for _, data_dir, _ in calls}
        self.assertEqual(len(data_dirs), 2, "one data dir per project, on every call: %r" % calls)
        self.assertNotIn(None, data_dirs)
        for data_dir in data_dirs:
            self.assertFalse(pathlib.Path(data_dir).is_relative_to(reconcile.FLEET_DIR), data_dir)
            self.assertEqual(sorted(verb for verb, d, _ in calls if d == data_dir), ["apply", "init", "plan", "show"], "a project's four steps share its data dir")
        self.assertEqual(len({cache for _, _, cache in calls}), 1, "one provider cache for the run")
        self.assertNotIn(None, {cache for _, _, cache in calls})
        (a0, a1), (b0, b1) = sorted(inits)
        self.assertLessEqual(a1, b0, "the second init started before the first ended")

    def test_a_worker_queued_behind_a_slow_init_fails_on_its_own_ceiling_with_the_queue_named(self):
        # Inits run one at a time, so a project's ceiling is charged the inits
        # ahead of it. When the slot comes too late, its own init is cut at
        # once: the line says how long it queued and that nothing is locked,
        # not that an apply left the state locked.
        order, lock = [], threading.Lock()

        def tofu(argv, timeout=None, **_):
            if argv[1] == "init":
                with lock:
                    order.append(argv)
                    first = len(order) == 1
                if first:
                    time.sleep(1.3)
                raise subprocess.TimeoutExpired(argv, timeout)
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8])
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(workers=2, ceiling_seconds=1))
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_FAILED, P8: reconcile.OUTCOME_FAILED})
        details = [d for _, d in outcomes.values()]
        self.assertTrue(all("nothing is locked" in d and "force-unlock" not in d for d in details), details)
        queued = sorted(int(re.search(r"after (\d+)s queued", d).group(1)) for d in details)
        self.assertEqual(queued[0], 0, "the first init queued behind nothing")
        self.assertGreaterEqual(queued[1], 1, "the second init queued behind the first")
        self.assertEqual(sorted(boskos.released), [P7, P8])

    def test_a_child_is_interrupted_once_whichever_side_of_the_forward_it_registered_on(self):
        # Registered before the forward: the snapshot carries it, and the
        # registration says "not missed". Registered after: the snapshot did
        # not, the registration says so, and the runner sends the one
        # interrupt. Never both: a second SIGINT ends tofu mid-operation.
        before, after = _FakeProc(), _FakeProc()
        try:
            self.assertFalse(reconcile._children_add(before))
            reconcile._begin_termination()
            self.assertEqual(before.signals, 1)
            self.assertTrue(reconcile._children_add(after), "missed the forward: the runner signals it")
            self.assertEqual(after.signals, 0)
        finally:
            reconcile._children_discard(before)
            reconcile._children_discard(after)
            reconcile._TERMINATING.clear()

    def test_the_forward_raises_the_flag_and_snapshots_under_the_registration_lock(self):
        # One lock hold on each side, so no registration can read the flag
        # between the forward's set and its snapshot.
        done = threading.Event()
        thread = threading.Thread(target=lambda: (reconcile._begin_termination(), done.set()))
        reconcile._CHILDREN_LOCK.acquire()
        try:
            try:
                thread.start()
                self.assertFalse(done.wait(0.3))
                self.assertFalse(reconcile._TERMINATING.is_set(), "raised only under the lock a registration holds across its check")
            finally:
                reconcile._CHILDREN_LOCK.release()
            self.assertTrue(done.wait(5))
            self.assertTrue(reconcile._TERMINATING.is_set())
        finally:
            # Unconditional: a flag left set would fail every later test
            # that reaches _tofu outside _run_workers.
            thread.join(5)
            reconcile._TERMINATING.clear()

    def test_projects_busy_all_run_read_not_free_whichever_worker_drains_at_the_budget(self):
        # Two workers: one applies P7 across the budget boundary while the
        # other polls P8 and P9, busy throughout. The applier reaches the stop
        # first and drains; the projects the poller asked for all run still
        # read "not free", not the budget.
        clock = _Clock()
        budget_over, p7_released = threading.Event(), threading.Event()
        p9 = "kube-agents-evals-9"

        class _Boskos_releasing(_Boskos):
            def __call__(self, request, timeout=None):
                out = super().__call__(request, timeout)
                if "/release?" in request.full_url and self.released[-1] == P7:
                    p7_released.set()
                return out

        def pause(seconds):
            clock.now += seconds + 1
            if clock.now >= 340:
                budget_over.set()
                p7_released.wait(10)
                time.sleep(0.3)

        inner = _Tofu({P7: UPDATE_ONLY})

        def tofu(argv, **kw):
            if argv[1] == "apply":
                budget_over.wait(10)
            return inner(argv, **kw)

        boskos = _Boskos_releasing(free=[P7])
        with mock.patch.object(reconcile, "clock", clock), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch.object(reconcile, "pause", pause), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7, P8, p9}, run=reconcile.Run(budget_seconds=400, ceiling_seconds=60, workers=2))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(outcomes[P8], (reconcile.OUTCOME_NOT_REACHED, reconcile.REASON_NOT_REACHED_BUSY))
        self.assertEqual(outcomes[p9], (reconcile.OUTCOME_NOT_REACHED, reconcile.REASON_NOT_REACHED_BUSY))

    def test_hold_signals_is_a_no_op_off_the_main_thread(self):
        before = signal.getsignal(signal.SIGINT)
        errors = []

        def body():
            try:
                boskos_pool._hold_signals(True)
                boskos_pool._hold_signals(False)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=body)
        t.start()
        t.join()
        self.assertEqual(errors, [])
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        self.assertEqual(boskos_pool._HOLD_DEPTH, 0)

    def test_a_termination_with_workers_interrupts_every_apply_and_releases_every_project(self):
        started = threading.Barrier(3)

        def tofu(argv, **_):
            if argv[1] == "apply":
                started.wait(timeout=15)
                # The fake stands in for a tofu that exits on the interrupt.
                deadline = time.monotonic() + 15
                while not reconcile.terminating() and time.monotonic() < deadline:
                    time.sleep(0.02)
                if not reconcile.terminating():
                    return subprocess.CompletedProcess(argv, 0, "", "")
                return subprocess.CompletedProcess(argv, 130, "", "interrupted")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        # Three mapped projects for two workers: the third must never start
        # once the termination has landed, and the report must say so.
        p9 = "kube-agents-evals-9"
        boskos = _Boskos(free=[P7, P8, p9])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        outcomes = {}

        def fire():
            started.wait(timeout=15)
            os.kill(os.getpid(), signal.SIGINT)

        fire_thread = threading.Thread(target=fire, daemon=True)
        try:
            fire_thread.start()
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN | {p9}, run=reconcile.Run(workers=2), outcomes=outcomes)
        finally:
            signal.signal(signal.SIGINT, previous)
            reconcile._TERMINATING.clear()
            boskos_pool._DEFERRED.clear()
            boskos_pool._HOLD_DEPTH = 0
            fire_thread.join(timeout=5)
        self.assertEqual(sorted(boskos.released), [P7, P8])
        self.assertEqual(sorted(boskos.acquired), [P7, P8], "no project is leased after the termination")
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_INTERRUPTED, P8: reconcile.OUTCOME_INTERRUPTED, p9: reconcile.OUTCOME_NOT_REACHED})
        self.assertTrue(all("force-unlock" in d for p, (_, d) in outcomes.items() if p != p9))
        self.assertIn("terminated", outcomes[p9][1])

    def test_the_drain_waits_on_the_workers_not_on_thread_join(self):
        # Python 3.12's Thread.join marks a thread stopped when the join is
        # interrupted by an exception, which is what the termination does to
        # the main thread; a drain built on join then returns before the
        # workers have released their projects. A join that answers at once,
        # as a stopped thread's would, must not shorten the drain.
        started = threading.Barrier(3)

        def tofu(argv, **_):
            if argv[1] == "apply":
                started.wait(timeout=15)
                deadline = time.monotonic() + 15
                while not reconcile.terminating() and time.monotonic() < deadline:
                    time.sleep(0.02)
                if not reconcile.terminating():
                    return subprocess.CompletedProcess(argv, 0, "", "")
                time.sleep(0.2)
                return subprocess.CompletedProcess(argv, 130, "", "interrupted")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        outcomes = {}

        def fire():
            started.wait(timeout=15)
            os.kill(os.getpid(), signal.SIGINT)

        fire_thread = threading.Thread(target=fire, daemon=True)
        try:
            fire_thread.start()
            with mock.patch.object(threading.Thread, "join", lambda self, timeout=None: None), mock.patch.object(
                boskos_pool.urllib.request, "urlopen", boskos
            ), mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(workers=2), outcomes=outcomes)
        finally:
            signal.signal(signal.SIGINT, previous)
            reconcile._TERMINATING.clear()
            boskos_pool._DEFERRED.clear()
            boskos_pool._HOLD_DEPTH = 0
            fire_thread.join(timeout=5)
        self.assertEqual(sorted(boskos.released), [P7, P8], "both holds were released before the termination propagated")

    def test_a_termination_landing_during_worker_startup_drains_started_workers(self):
        # A SIGINT landing while worker threads are being started must be
        # caught by the drain rather than escaping before _run_workers enters
        # its try block, ensuring started workers are drained and holds released.
        # A second SIGINT during the drain must also be deferred so the drain
        # finishes waiting and signaling children.
        orig_start = threading.Thread.start
        first_worker_seen = None
        second_fired = False
        in_apply = threading.Event()

        def wrapped_start(thread_self):
            nonlocal first_worker_seen
            if thread_self.name.startswith("fleet-reconcile-"):
                if first_worker_seen is None:
                    first_worker_seen = thread_self.name
                    orig_start(thread_self)
                    return
                # Wait until worker 0 is in apply before firing the startup SIGINT.
                # This guarantees worker 0 is waiting in apply rather than racing
                # startup against _begin_termination().
                in_apply.wait(timeout=15)
                os.kill(os.getpid(), signal.SIGINT)
            orig_start(thread_self)

        def tofu(argv, **_):
            nonlocal second_fired
            if argv[1] == "apply":
                in_apply.set()
                deadline = time.monotonic() + 15
                while not reconcile.terminating() and time.monotonic() < deadline:
                    time.sleep(0.02)
                if not reconcile.terminating():
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if not second_fired:
                    second_fired = True
                    os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.1)
                return subprocess.CompletedProcess(argv, 130, "", "interrupted")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        outcomes = {}
        with mock.patch.object(reconcile, "_children_signal", wraps=reconcile._children_signal) as mock_children_signal:
            try:
                with mock.patch.object(threading.Thread, "start", wrapped_start), mock.patch.object(
                    boskos_pool.urllib.request, "urlopen", boskos
                ), mock.patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(boskos_pool.Terminated):
                        reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(workers=2), outcomes=outcomes)
            finally:
                signal.signal(signal.SIGINT, previous)
                reconcile._TERMINATING.clear()
                boskos_pool._DEFERRED.clear()
                boskos_pool._HOLD_DEPTH = 0
            self.assertEqual(sorted(boskos.released), sorted(boskos.acquired), "all acquired holds were released before termination propagated")
            self.assertTrue(len(boskos.released) > 0, "at least one worker ran and released its hold")
            self.assertTrue(second_fired, "second signal was fired during drain")
            self.assertTrue(mock_children_signal.called, "_children_signal ran to completion despite second termination")

    def test_a_termination_before_workers_start_drains_without_waiting_on_unstarted_flags(self):
        # A termination observed before any worker thread is started (e.g. inside
        # _hold_signals(True) before the swap) leaves started_flags empty.
        # The drain must wait only on started workers and return promptly rather than
        # blocking for WORKER_DRAIN_SECONDS (150s) on unstarted flags in done.
        orig_hold = boskos_pool._hold_signals
        calls = []

        def hold_and_raise(block):
            calls.append(block)
            if block and len(calls) == 1:
                raise boskos_pool.Terminated("signal 2")
            return orig_hold(block)

        boskos = _Boskos(free=[P7, P8])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        outcomes = {}
        started_time = time.monotonic()
        with mock.patch.object(reconcile, "_children_signal", wraps=reconcile._children_signal) as mock_children_signal:
            try:
                with mock.patch.object(boskos_pool, "_hold_signals", hold_and_raise), mock.patch.object(
                    boskos_pool.urllib.request, "urlopen", boskos
                ), mock.patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(boskos_pool.Terminated):
                        reconcile.reconcile_pool(BOSKOS, OWNER, runner=lambda argv, **_: None, known=KNOWN, run=reconcile.Run(workers=2), outcomes=outcomes)
            finally:
                signal.signal(signal.SIGINT, previous)
                reconcile._TERMINATING.clear()
                boskos_pool._DEFERRED.clear()
                boskos_pool._HOLD_DEPTH = 0
            elapsed = time.monotonic() - started_time
            self.assertLess(elapsed, 5, "the drain returned immediately without waiting for WORKER_DRAIN_SECONDS on unstarted flags")
            self.assertTrue(mock_children_signal.called, "_children_signal was called")
            self.assertEqual(boskos.acquired, [], "no worker acquired a lease")

    def test_no_tofu_is_started_once_a_termination_has_landed(self):
        # The forward reaches the children alive at that instant; a worker
        # between two steps, or just out of its acquire, must not start the
        # next one under the drain timer.
        calls = []
        reconcile._TERMINATING.set()
        try:
            with self.assertRaises(boskos_pool.Terminated):
                reconcile._tofu(["plan"], lambda argv, **_: calls.append(argv), reconcile.clock() + 60)
        finally:
            reconcile._TERMINATING.clear()
        self.assertEqual(calls, [], "no child was spawned")

    def test_a_worker_between_steps_when_the_termination_lands_records_interrupted_and_plans_nothing(self):
        # Inits are serialised, so whichever project inits first is mid-apply
        # while the other is still in its init when the signal fires. The
        # late one must come back interrupted with no plan run, and both
        # released.
        started = threading.Barrier(3)
        verbs = {P7: [], P8: []}
        order = []

        def tofu(argv, **_):
            project = next(a.split("=", 2)[2].removesuffix("-tf-state") for a in argv if a.startswith("-backend-config=bucket=")) if argv[1] == "init" else tofu.current.get(threading.get_ident())
            if argv[1] == "init":
                tofu.current[threading.get_ident()] = project
                order.append(project)
            verbs[project].append(argv[1])
            if argv[1] == "init" and len(order) == 2:
                started.wait(timeout=15)
                while not reconcile.terminating():
                    time.sleep(0.02)
                time.sleep(0.1)
                return subprocess.CompletedProcess(argv, 0, "", "")
            if argv[1] == "apply":
                started.wait(timeout=15)
                while not reconcile.terminating():
                    time.sleep(0.02)
                return subprocess.CompletedProcess(argv, 130, "", "interrupted")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        tofu.current = {}
        boskos = _Boskos(free=[P7, P8])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        outcomes = {}

        def fire():
            started.wait(timeout=15)
            os.kill(os.getpid(), signal.SIGINT)

        fire_thread = threading.Thread(target=fire, daemon=True)
        try:
            fire_thread.start()
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(workers=2), outcomes=outcomes)
        finally:
            signal.signal(signal.SIGINT, previous)
            reconcile._TERMINATING.clear()
            boskos_pool._DEFERRED.clear()
            boskos_pool._HOLD_DEPTH = 0
            fire_thread.join(timeout=5)
        early, late = order
        self.assertEqual(verbs[late], ["init"], "the late project ran nothing after the termination")
        self.assertEqual(verbs[early][-1], "apply")
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_INTERRUPTED, P8: reconcile.OUTCOME_INTERRUPTED})
        self.assertIn("nothing is locked", outcomes[late][1])
        self.assertEqual(sorted(boskos.released), [P7, P8])

    def test_a_child_started_after_the_termination_landed_is_interrupted_at_once(self):
        # The forward reaches the children alive at that instant; one whose
        # Popen was in flight is not in the snapshot, so the runner itself
        # interrupts it as soon as it is registered.
        script = "import signal, sys, time; signal.signal(signal.SIGINT, lambda *a: sys.exit(130)); time.sleep(30)"
        # A child inherits an ignored SIGINT, and Python keeps it ignored until
        # the handler above is installed, so the interrupt would be dropped
        # and the child sleep on (#9618). A test process started in the
        # background by a non-interactive shell has it ignored. Exec resets a
        # caught signal to its default, so a handler here gives the child the
        # default disposition whatever this process inherited.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        reconcile._TERMINATING.set()
        started = time.monotonic()
        try:
            result = reconcile.tofu_runner([sys.executable, "-c", script], timeout=60)
        finally:
            reconcile._TERMINATING.clear()
            signal.signal(signal.SIGINT, previous)
        # The interrupt may land before the child installs its handler. Before
        # Python has installed its own, the default action ends it (-2). Once
        # Python has, but at any point while the interpreter is still starting
        # (initialising its streams, importing site, importing the modules this
        # script names), the KeyboardInterrupt ends the start with exit 1 and a
        # KeyboardInterrupt on stderr, sometimes under a "Fatal Python error"
        # header (#10734). Either way it ends now, not at the drain's kill. A
        # KeyboardInterrupt on stderr means a SIGINT reached the child, so this
        # can't pass for a runner that never interrupted it; the timing bound
        # below catches that too.
        started_up = result.returncode in (130, -signal.SIGINT)
        cut_short = result.returncode == 1 and "KeyboardInterrupt" in result.stderr
        self.assertTrue(started_up or cut_short, (result.returncode, result.stderr))
        self.assertLess(time.monotonic() - started, 10)

    def test_a_termination_reaches_the_live_tofu_children_of_the_workers(self):
        # Real children this time: each worker's apply is a process that
        # exits 130 on SIGINT. Signals reach the main thread only, so it is
        # the forward in _run_workers that must stop them.
        #
        # Timing: on a loaded runner the two children can take many seconds
        # to start. fire() waits up to CHILD_START_S for both, and the exit is
        # timed from the moment it sent the interrupt, not from the test's
        # start, so a slow start is not read as a slow exit. A child the
        # interrupt missed sleeps out CHILD_SLEEP_S before the run returns
        # (tofu_runner waits for it), so the exit-time assertion catches it
        # only while the sleep outlasts the latest fire plus the exit bound:
        # hence the sleep is derived from the two, with a margin.
        CHILD_START_S, EXIT_BOUND_S = 60, 20
        CHILD_SLEEP_S = CHILD_START_S + EXIT_BOUND_S + 10
        with tempfile.TemporaryDirectory() as tmp:
            # The handler goes in before the pidfile, so a pidfile means the
            # child is ready for the interrupt: a child started with SIGINT
            # ignored (as a backgrounded run inherits it) would otherwise drop
            # an interrupt that lands between the two.
            script = "import os, signal, sys, time; signal.signal(signal.SIGINT, lambda *a: sys.exit(130)); open(os.path.join(%r, str(os.getpid())), 'w').close(); time.sleep(%d)" % (tmp, CHILD_SLEEP_S)

            def tofu(argv, **kw):
                if argv[1] == "apply":
                    return reconcile.tofu_runner([sys.executable, "-c", script], timeout=kw.get("timeout"))
                if argv[1] == "plan":
                    return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
                if argv[1] == "show":
                    return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
                return subprocess.CompletedProcess(argv, 0, "", "")

            fired_at = []
            # Set once the run returns, so fire() stops polling instead of
            # outliving the test (and the temporary directory it reads).
            stop = threading.Event()

            def fire():
                deadline = time.monotonic() + CHILD_START_S
                while time.monotonic() < deadline and not stop.wait(0.02):
                    if len(os.listdir(tmp)) >= 2:
                        fired_at.append(time.monotonic())
                        os.kill(os.getpid(), signal.SIGINT)
                        return

            boskos = _Boskos(free=[P7, P8])
            previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
            outcomes = {}
            fire_thread = threading.Thread(target=fire, daemon=True)
            terminated = False
            started = time.monotonic()
            try:
                fire_thread.start()
                with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
                    try:
                        reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(workers=2), outcomes=outcomes)
                    except boskos_pool.Terminated:
                        terminated = True
            finally:
                ended = time.monotonic()
                stop.set()
                signal.signal(signal.SIGINT, previous)
                reconcile._TERMINATING.clear()
                boskos_pool._DEFERRED.clear()
                boskos_pool._HOLD_DEPTH = 0
                fire_thread.join(timeout=5)
            # In this order, so a slow start (or a run that ended before its
            # children started) is named as one rather than surfacing as a
            # run that wasn't terminated.
            if not fired_at and ended - started < CHILD_START_S:
                self.fail("the run ended before both children started, so no interrupt was sent")
            self.assertTrue(fired_at, f"both children didn't start within {CHILD_START_S} s, so no interrupt was sent")
            self.assertTrue(terminated, "the run didn't stop on the interrupt (Terminated not raised)")
            self.assertLess(time.monotonic() - fired_at[0], EXIT_BOUND_S,
                            f"the children exited on the interrupt, not on the {CHILD_SLEEP_S} s sleep")
            pids = [int(name) for name in os.listdir(tmp)]
            self.assertEqual(len(pids), 2)
            for pid in pids:
                with self.assertRaises(ProcessLookupError, msg="a child is still running"):
                    os.kill(pid, 0)
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_INTERRUPTED, P8: reconcile.OUTCOME_INTERRUPTED})
        self.assertEqual(sorted(boskos.released), [P7, P8])

    def test_a_worker_that_hits_a_boskos_fault_records_its_project_and_stops_the_run(self):
        p9 = "kube-agents-evals-9"
        boskos = _Boskos_failing_one(free=[P7, P8, p9])
        slow = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY, p9: UPDATE_ONLY})
        run = reconcile.Run(workers=2)
        stopped = threading.Event()
        real_stop = run.stop

        def record_stop(reason):
            try:
                real_stop(reason)
            finally:
                stopped.set()

        run.stop = record_stop

        def synced_tofu(argv, **kwargs):
            if argv[1] == "apply":
                stopped.wait(timeout=WORKER_SYNC_TIMEOUT_SECONDS)
            return slow(argv, **kwargs)

        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(urllib.error.HTTPError):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=synced_tofu, known=KNOWN | {p9}, run=run, outcomes=outcomes)
        self.assertTrue(stopped.is_set(), "the Boskos fault stopped the run before P7 finished")
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_FAILED)
        self.assertIn("500", outcomes[P8][1])
        self.assertEqual(outcomes[p9][0], reconcile.OUTCOME_NOT_REACHED, "the other worker stopped rather than leasing on under a failing Boskos")
        self.assertIn("error", outcomes[p9][1])
        self.assertEqual(sorted(boskos.released), [P7])

    def test_a_stop_recorded_between_stop_reason_and_the_queue_lock_still_drains_pending(self):
        # Regression: worker() checks run.stop_reason() outside run.lock; if a
        # sibling calls run.stop() before worker() acquires run.lock, the
        # re-check under the lock must drain pending instead of leasing p9.
        p9 = "kube-agents-evals-9"
        entered_window = threading.Event()
        sibling_stopped = threading.Event()

        class _Boskos_failing_after_window(_Boskos):
            def __call__(self, request, timeout=None):
                if "/acquirebystate?" in request.full_url and "names=%s" % P8 in request.full_url:
                    entered_window.wait(timeout=WORKER_SYNC_TIMEOUT_SECONDS)
                    raise _http_error(500, request.full_url)
                return super().__call__(request, timeout)

        boskos = _Boskos_failing_after_window(free=[P7, P8, p9])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY, p9: UPDATE_ONLY})
        run = reconcile.Run(workers=2)
        real_stop = run.stop
        real_stop_reason = run.stop_reason
        count_lock = threading.Lock()
        stop_calls = [0]
        window_result = []

        def record_stop(reason):
            try:
                real_stop(reason)
            finally:
                sibling_stopped.set()

        def paused_stop_reason():
            result = real_stop_reason()
            with count_lock:
                stop_calls[0] += 1
                call_no = stop_calls[0]
            if call_no == 3:
                window_result.append(result)
                entered_window.set()
                sibling_stopped.wait(timeout=WORKER_SYNC_TIMEOUT_SECONDS)
            return result

        run.stop = record_stop
        run.stop_reason = paused_stop_reason

        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(urllib.error.HTTPError):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN | {p9}, run=run, outcomes=outcomes)
        self.assertEqual(window_result, [None], "worker saw None from stop_reason() before the sibling stopped the run")
        self.assertTrue(sibling_stopped.is_set(), "sibling recorded the stop before the paused worker acquired run.lock")
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_FAILED)
        self.assertEqual(outcomes[p9][0], reconcile.OUTCOME_NOT_REACHED)
        self.assertIn("error", outcomes[p9][1])
        self.assertNotIn(p9, boskos.acquired)
        self.assertEqual(sorted(boskos.released), [P7])

    def test_a_termination_between_stop_reason_and_the_queue_lock_drains_without_leasing(self):
        # Regression: if a termination lands (_TERMINATING set, run._stop still
        # None) after stop_reason() returns None and before worker() acquires
        # run.lock, the under-lock terminating() check drains pending without
        # acquiring another Boskos lease. Runs with two workers so _run_workers
        # (where _begin_termination sets _TERMINATING) drives the worker loop.
        p9 = "kube-agents-evals-9"
        p9_resolved = threading.Event()
        stop_at_p9 = []

        class _Boskos_holding_p8(_Boskos):
            def __call__(self, request, timeout=None):
                if "/acquirebystate?" in request.full_url and "names=%s" % P8 in request.full_url:
                    p9_resolved.wait(timeout=WORKER_SYNC_TIMEOUT_SECONDS)
                return super().__call__(request, timeout)

        class _WatchingOutcomes(dict):
            def __setitem__(self, key, value):
                super().__setitem__(key, value)
                if key == p9:
                    stop_at_p9.append(run._stop)
                    p9_resolved.set()

        boskos = _Boskos_holding_p8(free=[P7, P8, p9])
        tofu = _Tofu({P7: UPDATE_ONLY, P8: UPDATE_ONLY, p9: UPDATE_ONLY})
        run = reconcile.Run(workers=2)
        real_stop_reason = run.stop_reason
        count_lock = threading.Lock()
        stop_calls = [0]
        window_result = []

        def terminating_after_stop_reason():
            result = real_stop_reason()
            with count_lock:
                stop_calls[0] += 1
                call_no = stop_calls[0]
            if call_no == 3:
                window_result.append(result)
                reconcile._TERMINATING.set()
            return result

        run.stop_reason = terminating_after_stop_reason
        outcomes = _WatchingOutcomes()
        try:
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN | {p9}, run=run, outcomes=outcomes)
        finally:
            reconcile._TERMINATING.clear()
        self.assertTrue(p9_resolved.is_set(), "p9 was drained before P8 finished waiting")
        self.assertEqual(window_result, [None])
        self.assertEqual(stop_at_p9, [None], "run._stop was still None when terminating() drained p9")
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_INTERRUPTED)
        self.assertEqual(outcomes[p9], (reconcile.OUTCOME_NOT_REACHED, reconcile.REASON_NOT_REACHED_TERMINATED))
        self.assertNotIn(p9, boskos.acquired, "p9 was not leased once termination landed")
        self.assertEqual(sorted(boskos.acquired), [P7, P8])
        self.assertEqual(sorted(boskos.released), [P7, P8])

    def test_a_termination_inside_the_stop_check_still_lists_the_rest_on_the_named_path(self):
        run = reconcile.Run()
        calls = []

        def stop_reason():
            calls.append(1)
            if len(calls) == 2:
                raise boskos_pool.Terminated("signal 15")
            return None

        boskos = _Boskos(free=[P7, P8])
        outcomes = {}
        with mock.patch.object(run, "stop_reason", stop_reason), mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_named([P7, P8], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN, outcomes=outcomes, run=run)
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_NOT_REACHED})

    def test_the_stray_check_does_not_reconcile_a_project_this_run_already_applied(self):
        # Real Boskos frees a released project at once, so the anonymous
        # acquire usually hands back the first project the pass reconciled.
        class _Boskos_refreeing(_Boskos):
            def __call__(self, request, timeout=None):
                out = super().__call__(request, timeout)
                if "/release?" in request.full_url:
                    self.free.append(self.released[-1])
                return out

        boskos = _Boskos_refreeing(free=[P7])
        tofu = _Tofu({P7: UPDATE_ONLY})
        run = reconcile.Run()
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, run=run)
        self.assertEqual(tofu.verbs().count("apply"), 1, "applied once")
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(boskos.released, [P7, P7, P7], "handed back and released untouched, until the first repeat ends the check")

    def test_a_stray_registration_is_not_counted_as_visited(self):
        stray = "kube-agents-evals-99"
        boskos = _Boskos(free=[P7, stray])
        run = reconcile.Run()
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known={P7}, run=run, outcomes={})
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "r.json"
            reconcile.write_report(str(report), argparse.Namespace(project=None, drifted=False, dry_run=False), outcomes, 1, None, 0, run)
            doc = json.loads(report.read_text())
        self.assertEqual((doc["visited"], doc["mapped"]), (1, 1))
        self.assertEqual(doc["outcomes"][stray]["outcome"], reconcile.OUTCOME_FAILED)

    def test_a_termination_across_the_acquire_on_the_single_worker_pool_path_keeps_the_project_on_the_record(self):
        class _Boskos_signalling_acquire(_Boskos):
            def __call__(self, request, timeout=None):
                out = super().__call__(request, timeout)
                if "/acquirebystate?" in request.full_url:
                    os.kill(os.getpid(), signal.SIGINT)
                return out

        boskos = _Boskos_signalling_acquire(free=[P7, P8])
        previous = signal.signal(signal.SIGINT, boskos_pool.terminate)
        outcomes = {}
        try:
            with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
                with self.assertRaises(boskos_pool.Terminated):
                    reconcile.reconcile_pool(BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN, run=reconcile.Run(), outcomes=outcomes)
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertEqual(boskos.released, [P7], "acquired, never applied, given back")
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_NOT_REACHED, P8: reconcile.OUTCOME_NOT_REACHED})

    def test_a_stray_touched_during_the_pass_is_still_found(self):
        # Boskos hands out the free project untouched the longest. A presubmit
        # that leased the stray mid-pass makes it newer than the projects the
        # pass released first, so one acquire returns a mapped project; the
        # check keeps acquiring, releasing each untouched, until a project
        # already on the record comes back, and the stray is met before that.
        stray = "kube-agents-evals-99"

        class _Boskos_stray_newer(_Boskos):
            def __call__(self, request, timeout=None):
                out = super().__call__(request, timeout)
                if "/release?" in request.full_url:
                    self.free.append(self.released[-1])
                    if stray not in self.free and stray not in self.acquired:
                        self.free.append(stray)
                return out

        boskos = _Boskos_stray_newer(free=[P7])
        tofu = _Tofu({P7: UPDATE_ONLY})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, run=reconcile.Run())
        self.assertEqual(outcomes[stray], (reconcile.OUTCOME_FAILED, reconcile.REASON_UNMAPPED))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(tofu.verbs().count("apply"), 1)
        self.assertEqual(boskos.released, [P7, P7, stray, P7], "the pass, then the check cycles the free pool once: mapped untouched, stray failed, first repeat ends it")
        self.assertEqual(boskos.walked, 3)

    def test_a_registration_outside_the_mapping_is_still_found_and_reported(self):
        # After the by-name pass, anonymous acquires: a project Boskos hands
        # out that the mapping lacks is released untouched and failed, as
        # the walk used to do, so the mismatch reds the run. The stray, then
        # an empty pool, ends the check.
        stray = "kube-agents-evals-99"
        boskos = _Boskos(free=[P7, stray])
        tofu = _Tofu({P7: UPDATE_ONLY})
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            outcomes = reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known={P7}, run=reconcile.Run())
        self.assertEqual(outcomes[stray], (reconcile.OUTCOME_FAILED, reconcile.REASON_UNMAPPED))
        self.assertEqual(outcomes[P7][0], reconcile.OUTCOME_APPLIED)
        self.assertEqual(sorted(boskos.released), [P7, stray])
        self.assertEqual(boskos.walked, 2)
        self.assertNotIn(stray, " ".join(" ".join(c) for c in tofu.calls))

    def test_a_project_outside_the_mapping_is_failed_but_not_counted_visited(self):
        boskos = _Boskos(free=[P7])
        run = reconcile.Run()
        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            reconcile.reconcile_named([P7, "kube-agents-evals-99"], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN, outcomes=outcomes, run=run)
        self.assertEqual(outcomes["kube-agents-evals-99"][0], reconcile.OUTCOME_FAILED)
        self.assertEqual(reconcile.visited_count(outcomes, run), 1, "held one project, not two")

    def test_a_named_run_that_loses_boskos_records_the_project_and_the_rest(self):
        p9 = "kube-agents-evals-9"
        boskos = _Boskos_failing_one(free=[P7, P8, p9])
        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(urllib.error.HTTPError):
                reconcile.reconcile_named([P7, P8, p9], BOSKOS, OWNER, runner=_Tofu({P7: UPDATE_ONLY}), known=KNOWN | {p9}, outcomes=outcomes)
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_APPLIED, P8: reconcile.OUTCOME_FAILED, p9: reconcile.OUTCOME_NOT_REACHED})
        self.assertIn("500", outcomes[P8][1])

    def test_a_single_worker_termination_still_lists_the_pending_projects(self):
        def tofu(argv, **_):
            if argv[1] == "apply":
                raise boskos_pool.Terminated("signal 15")
            if argv[1] == "plan":
                return subprocess.CompletedProcess(argv, reconcile.PLAN_HAS_CHANGES, "", "")
            if argv[1] == "show":
                return subprocess.CompletedProcess(argv, 0, UPDATE_ONLY, "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        boskos = _Boskos(free=[P7, P8])
        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_pool(BOSKOS, OWNER, runner=tofu, known=KNOWN, run=reconcile.Run(), outcomes=outcomes)
        self.assertEqual({p: o for p, (o, _) in outcomes.items()}, {P7: reconcile.OUTCOME_INTERRUPTED, P8: reconcile.OUTCOME_NOT_REACHED})
        self.assertIn("terminated", outcomes[P8][1])
        # The named arm too.
        boskos = _Boskos(free=[P7, P8])
        outcomes = {}
        with mock.patch.object(boskos_pool.urllib.request, "urlopen", boskos), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(boskos_pool.Terminated):
                reconcile.reconcile_named([P7, P8], BOSKOS, OWNER, runner=tofu, known=KNOWN, outcomes=outcomes)
        self.assertEqual(outcomes[P8][0], reconcile.OUTCOME_NOT_REACHED)

if __name__ == "__main__":
    unittest.main()
