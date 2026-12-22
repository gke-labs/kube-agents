"""Tests for the pure helpers behind the stockout E2E fixture.

`tests/e2e/test_stockout_investigation.py` only runs in the release-candidate pipeline,
against a live GKE cluster, once a day at best. Its helpers, though, are functions over
strings and JSON: which workload kind exists, which pod belongs to the current revision,
whether a wait was cut short by its own ceiling or by the fixture's budget, and whether a
kubectl that never answered is being read as "the object is absent". Every one of those has
already been wrong at least once, and each time the cost was a release cycle rather than a
pull request, because nothing outside the pipeline exercised them.

So they are exercised here, with kubectl replaced by a stub. Nothing in this file touches a
cluster or a network; the module under test is imported for its functions and its fixture
never runs.

The one non-pure assertion is the rollout budget, which is read from the workflow that owns
it rather than hardcoded, the way tests/test_gateway_rollout_budgets.py does — a fixture
whose gate drifts below the deploy workflow's is the H1 defect this suite exists to keep
from coming back.
"""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import time
import types
import unittest
import warnings
from unittest import mock

import yaml

from test_gateway_rollout_budgets import _rollout_gate_seconds

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_FIXTURE = _ROOT / "tests" / "e2e" / "test_stockout_investigation.py"
_CLEAN_SCRIPT = _ROOT / "tests" / "e2e" / "stockout_scenarios" / "lib" / "clean_stale_kanban_tasks.py"
_UPGRADE_SCRIPT = _ROOT / "upgrade.sh"
_E2E_RUN_WORKFLOW = _ROOT / ".github" / "workflows" / "e2e-run.yml"
_E2E_CONFIG = _ROOT / "tests" / "e2e" / "e2e_config.yaml"


def _load_clean_script_module():
    spec = importlib.util.spec_from_file_location("clean_stale_kanban_tasks", _CLEAN_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


csk = _load_clean_script_module()


class _StubFailure(Exception):
    """What the stubbed pytest.fail and pytest.skip raise."""


class _StubSkip(_StubFailure):
    """Raised when pytest.skip is called."""


class _StubFail(_StubFailure):
    """Raised when pytest.fail is called."""


def _pytest_stub() -> types.ModuleType:
    """A stand-in for pytest, which no unit-test job installs.

    `tests/test_*.py` is collected by python-tests.yml, which installs
    requirements-test.txt and not pytest: pytest lives in tests/e2e/requirements.txt and
    nothing else installs it, so importing the module under test for real reds that job
    on every PR that touches this directory.

    The module touches four attributes: `fixture` and `mark.parametrize` at import time,
    and `fail` and `skip` when a helper rejects something. A fifth added later raises
    AttributeError naming it, which is the intended way to find out.
    """
    stub = types.ModuleType("pytest")
    stub.fixture = lambda *args, **kwargs: (lambda func: func)
    mark = types.SimpleNamespace(parametrize=lambda *args, **kwargs: (lambda func: func))
    stub.mark = mark

    def _fail(msg="", pytrace=True):
        raise _StubFail(msg)

    def _skip(msg="", **kwargs):
        raise _StubSkip(msg)

    stub.fail = _fail
    stub.skip = _skip
    return stub


def _load_fixture_module():
    """Import the e2e module by path, with pytest stubbed.

    By path because `tests/e2e` is not a package and the module name starts with `test_`,
    so a plain import would either fail or invite this file's own runner to collect it
    twice. Importing it runs module-level code only: constants, function definitions and
    the two decorators. No cluster call happens until a fixture is requested.

    The stub replaces pytest even where the real package is installed, for the reason the
    sibling loader in test_e2e_github_repo_resolution.py gives: `make test-python` runs on
    an interpreter without pytest, so the stub is what makes the import possible at all
    there, and forcing it everywhere keeps the module the same shape in both places. Under
    real pytest `@pytest.fixture` returns an object that raises when called directly, so a
    test reaching for the undecorated function would pass on a checkout with
    tests/e2e/requirements.txt installed and fail without it.

    sys.modules is restored on the way out so nothing afterwards picks the stub up.
    """
    with mock.patch.dict(sys.modules, {"pytest": _pytest_stub()}):
        spec = importlib.util.spec_from_file_location("_stockout_fixture", _FIXTURE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


sof = _load_fixture_module()


def _completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=["kubectl"], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class RemainingTest(unittest.TestCase):
    """_remaining has to say which ceiling bound it, not just how long is left."""

    def test_cap_binds_when_budget_is_generous(self):
        seconds, bound = sof._remaining(time.time() + 10_000, 120)
        self.assertEqual(seconds, 120)
        self.assertEqual(bound, "its own ceiling")

    def test_budget_binds_when_it_is_the_smaller(self):
        seconds, bound = sof._remaining(time.time() + 5, 120)
        self.assertLessEqual(seconds, 5)
        self.assertEqual(bound, "the fixture's budget")

    def test_exhausted_budget_is_zero_not_negative(self):
        seconds, bound = sof._remaining(time.time() - 60, 120)
        self.assertEqual(seconds, 0)
        self.assertEqual(bound, "the fixture's budget")


class AsTextTest(unittest.TestCase):
    """TimeoutExpired hands back bytes even in text mode; a b'...' blob is unreadable."""

    def test_bytes_are_decoded(self):
        self.assertEqual(sof._as_text(b"step 5\nstep 6"), "step 5\nstep 6")

    def test_undecodable_bytes_do_not_raise(self):
        self.assertIn("�", sof._as_text(b"\xff\xfe"))

    def test_none_is_empty(self):
        self.assertEqual(sof._as_text(None), "")


class KubectlTimeoutTest(unittest.TestCase):
    """A kubectl that never answered must not be readable as "the object is absent"."""

    def test_timeout_becomes_a_distinguishable_returncode(self):
        with mock.patch.object(sof.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(cmd="kubectl", timeout=30)):
            res = sof._kubectl("get", "pods")
        self.assertEqual(res.returncode, sof._KUBECTL_TIMEOUT_RC)
        self.assertIn("did not answer", res.stderr)

    def test_fail_on_timeout_raises_instead_of_returning_a_failure(self):
        with mock.patch.object(sof.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(cmd="kubectl", timeout=30)):
            with self.assertRaises(BaseException) as caught:
                sof._kubectl("get", "deployment", "x", fail_on_timeout=True)
        self.assertIn("did not answer", str(caught.exception))

    def test_a_real_failure_is_passed_through_unchanged(self):
        with mock.patch.object(sof.subprocess, "run",
                               return_value=_completed(returncode=1, stderr="NotFound")):
            res = sof._kubectl("get", "deployment", "x")
        self.assertEqual(res.returncode, 1)
        self.assertNotEqual(res.returncode, sof._KUBECTL_TIMEOUT_RC)


class GatewayWorkloadTest(unittest.TestCase):
    def test_statefulset_is_found_when_there_is_no_deployment(self):
        def fake(*args, **kwargs):
            return _completed(returncode=0 if "statefulset" in args else 1)

        with mock.patch.object(sof, "_kubectl", side_effect=fake):
            kind, name = sof._gateway_workload("platform-agent", "ns")
        self.assertEqual((kind, name), ("statefulset", "platform-agent-gateway"))

    def test_neither_present_reports_no_kind(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(returncode=1)):
            kind, name = sof._gateway_workload("platform-agent", "ns")
        self.assertIsNone(kind)
        self.assertEqual(name, "platform-agent-gateway")

    def test_existence_probes_are_ground_truth(self):
        """A slow API server must not be reported as a missing gateway."""
        seen = []

        def fake(*args, **kwargs):
            seen.append(kwargs.get("fail_on_timeout", False))
            return _completed(returncode=1)

        with mock.patch.object(sof, "_kubectl", side_effect=fake):
            sof._gateway_workload("platform-agent", "ns")
        self.assertTrue(all(seen), "existence probes must pass fail_on_timeout")


class GenerationTest(unittest.TestCase):
    def test_parses_an_integer(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(stdout="7\n")):
            self.assertEqual(sof._generation("deployment", "d", "ns"), 7)

    def test_absent_object_is_none(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(returncode=1)):
            self.assertIsNone(sof._generation("deployment", "d", "ns"))

    def test_unparseable_output_is_none_rather_than_an_exception(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(stdout="")):
            self.assertIsNone(sof._generation("deployment", "d", "ns"))


class CurrentRevisionSelectorTest(unittest.TestCase):
    """The rollback case: Kubernetes scales up an OLDER ReplicaSet, and the newest one
    reporting replicas is then the one being drained."""

    @staticmethod
    def _rs(name, pod_hash, revision, replicas):
        return {
            "metadata": {
                "name": name,
                "labels": {"pod-template-hash": pod_hash},
                "annotations": {"deployment.kubernetes.io/revision": revision},
            },
            "status": {"replicas": replicas},
        }

    def _selector_for(self, deployment_revision, replicasets):
        def fake(*args, **kwargs):
            if args[1] == "deployment":
                return _completed(stdout=deployment_revision)
            return _completed(stdout=json.dumps({"items": replicasets}))

        with mock.patch.object(sof, "_kubectl", side_effect=fake):
            return sof._current_revision_selector("deployment", "platform-agent-gateway", "ns")

    def test_picks_the_replicaset_matching_the_deployment_revision(self):
        selector = self._selector_for("3", [
            self._rs("rs-old", "aaa", "2", 0),
            self._rs("rs-new", "bbb", "3", 2),
        ])
        self.assertEqual(selector, "pod-template-hash=bbb")

    def test_rollback_picks_the_older_replicaset_the_deployment_points_at(self):
        # Revision 4 is a rollback to the template revision 2 used: the annotation moves to
        # the ReplicaSet being scaled UP, which is the older one by creation time. Choosing
        # "newest with replicas > 0" would pin rs-draining and probe a dying pod.
        selector = self._selector_for("4", [
            self._rs("rs-restored", "aaa", "4", 2),
            self._rs("rs-draining", "bbb", "3", 1),
        ])
        self.assertEqual(selector, "pod-template-hash=aaa")

    def test_no_matching_replicaset_yields_no_selector(self):
        self.assertIsNone(self._selector_for("9", [self._rs("rs", "aaa", "3", 1)]))

    def test_statefulset_uses_the_update_revision(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(stdout="gw-7c9\n")):
            selector = sof._current_revision_selector("statefulset", "gw", "ns")
        self.assertEqual(selector, "controller-revision-hash=gw-7c9")


class GatewayPodTest(unittest.TestCase):
    """Three ways to come back empty, three different places to send the reader."""

    @staticmethod
    def _pod(name, phase="Running", ready=True, deleting=False):
        meta = {"name": name}
        if deleting:
            meta["deletionTimestamp"] = "2026-08-26T00:00:00Z"
        return {
            "metadata": meta,
            "status": {
                "phase": phase,
                "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            },
        }

    def _resolve(self, pods, revision="pod-template-hash=bbb"):
        with mock.patch.object(sof, "_kubectl",
                               return_value=_completed(stdout=json.dumps({"items": pods}))):
            return sof._gateway_pod("platform-agent", "ns", revision)

    def test_ready_pod_is_returned(self):
        pod, detail = self._resolve([self._pod("gw-new")])
        self.assertEqual(pod, "gw-new")
        self.assertEqual(detail, "")

    def test_terminating_pod_is_skipped_in_favour_of_a_live_one(self):
        pod, _ = self._resolve([self._pod("gw-old", deleting=True), self._pod("gw-new")])
        self.assertEqual(pod, "gw-new")

    def test_no_pods_names_the_selector(self):
        pod, detail = self._resolve([])
        self.assertIsNone(pod)
        self.assertIn("no pod matches", detail)
        self.assertIn("pod-template-hash=bbb", detail)

    def test_pod_present_but_unready_says_so_rather_than_no_pod(self):
        pod, detail = self._resolve([self._pod("gw-new", ready=False)])
        self.assertIsNone(pod)
        self.assertIn("none is usable", detail)
        self.assertIn("Running, not Ready", detail)
        self.assertNotIn("no pod matches", detail)

    def test_only_terminating_pods_is_reported_as_terminating(self):
        pod, detail = self._resolve([self._pod("gw-old", deleting=True)])
        self.assertIsNone(pod)
        self.assertIn("terminating", detail)

    def test_a_failed_list_is_not_reported_as_an_empty_one(self):
        with mock.patch.object(sof, "_kubectl",
                               return_value=_completed(returncode=1, stderr="forbidden")):
            pod, detail = sof._gateway_pod("platform-agent", "ns", None)
        self.assertIsNone(pod)
        self.assertIn("could not list pods", detail)


class SkillPathTest(unittest.TestCase):
    """The probe path has to follow the CR's agentHome, not a shell variable the exec
    environment does not carry."""

    def _probe_path(self, agent_home, target_profile):
        calls = []

        def fake_kubectl(*args, **kwargs):
            if "exec" in args:
                calls.append(args[-1])
                return _completed(stdout="PRESENT\n")
            if "platformagent" in args:
                return _completed(stdout=agent_home)
            return _completed(stdout=json.dumps(
                {"items": [GatewayPodTest._pod("gw-1")]}))

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl):
            with mock.patch.object(sof, "_current_revision_selector", return_value=None):
                sof._verify_skill_mounted("platform-agent", "ns", target_profile,
                                          "deployment", "gw", time.time() + 60)
        return calls[0]

    def test_targeted_profile_path_follows_the_cr_agent_home(self):
        self.assertIn("/var/agent/profiles/platform/plugins/gkestockoutinvestigator/",
                      self._probe_path("/var/agent", "platform"))

    def test_default_profile_lives_at_the_home_root(self):
        path = self._probe_path("/opt/data", "")
        self.assertIn("/opt/data/plugins/gkestockoutinvestigator/", path)
        self.assertNotIn("/profiles/", path)

    def test_unset_agent_home_falls_back_to_the_crd_default(self):
        self.assertIn("/opt/data/profiles/platform/", self._probe_path("", "platform"))

    def test_hermes_home_is_not_expanded_in_the_probe(self):
        self.assertNotIn("HERMES_HOME", self._probe_path("/opt/data", "platform"))


class SkillMountTest(unittest.TestCase):
    """The verdict on the mount has to distinguish "the file is absent" from "nobody
    looked", because only the first is a statement about the plugin."""

    def _verify(self, kind, revision, on_exec="PRESENT\n", window=60):
        execs = []

        def fake_kubectl(*args, **kwargs):
            if "platformagent" in args:
                return _completed(stdout="/opt/data")
            if "exec" in args:
                execs.append(args)
                return _completed(stdout=on_exec)
            return _completed(stdout=json.dumps({"items": [GatewayPodTest._pod("gw-old")]}))

        # sleep is stubbed so a retry path costs no wall time; the loop still spends its
        # window because the deadline is real, and `window=0` is what makes that one pass.
        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.object(sof, "_current_revision_selector", return_value=revision), \
                mock.patch.object(sof.time, "sleep"):
            result = sof._verify_skill_mounted("platform-agent", "ns", "platform", kind,
                                               "gw", time.time() + window)
        return result, execs

    def test_a_present_skill_returns_the_pod_it_was_found_in(self):
        pod, execs = self._verify("deployment", "pod-template-hash=aaa")
        self.assertEqual(pod, "gw-old")
        self.assertEqual(len(execs), 1)

    def test_an_unpinned_revision_still_probes(self):
        # _current_revision_selector returns None on a timeout, a missing revision
        # annotation or unparseable JSON. _gateway_pod then lists unfiltered, which is
        # weaker but still the best answer available — refusing to probe would turn a slow
        # API server into a verdict about the plugin.
        pod, execs = self._verify("deployment", None)
        self.assertEqual(pod, "gw-old")
        self.assertEqual(len(execs), 1)

    def test_statefulset_is_pinned_by_controller_revision_hash(self):
        pod, execs = self._verify("statefulset", "controller-revision-hash=gw-7c9")
        self.assertEqual(pod, "gw-old")
        self.assertEqual(len(execs), 1)

    def test_absent_skill_is_retried_before_it_is_called_conclusive(self):
        # Under leader election a Ready pod may not have reached `exec` yet, so ABSENT is
        # transient; the window has to be spent before the verdict.
        with self.assertRaises(BaseException) as caught:
            self._verify("deployment", "pod-template-hash=aaa", on_exec="ABSENT\n", window=0)
        self.assertIn("is not mounted in gw-old", str(caught.exception))

    def test_an_exec_that_never_ran_is_reported_as_inconclusive(self):
        """A failed exec is not evidence about the plugin, and must not read as any."""
        def fake_kubectl(*args, **kwargs):
            if "platformagent" in args:
                return _completed(stdout="/opt/data")
            if "exec" in args:
                return _completed(returncode=1, stderr="error dialing backend")
            return _completed(stdout=json.dumps({"items": [GatewayPodTest._pod("gw-old")]}))

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.object(sof, "_current_revision_selector", return_value=None), \
                mock.patch.object(sof.time, "sleep"):
            with self.assertRaises(BaseException) as caught:
                sof._verify_skill_mounted("platform-agent", "ns", "platform", "deployment",
                                          "gw", time.time())
        message = str(caught.exception)
        self.assertIn("Could not establish", message)
        self.assertNotIn("is not mounted", message)


class BudgetTest(unittest.TestCase):
    """The fixture's ceiling has to stay under what the job that runs it allows."""

    def test_rollout_gate_stays_under_the_deploy_workflow_cold_boot_budget(self):
        # Deliberately not equal to it. The deploy workflow's gate covers a gateway being
        # started from nothing; this fixture runs after step 2 has already provisioned the
        # environment and waited for the pod, so what is left is a re-template on a warm
        # node. Asserting the relation rather than the number keeps this honest if the
        # deploy workflow's own budget moves. The helper is imported rather than the regex
        # rewritten: test_gateway_rollout_budgets.py owns that expression.
        self.assertLess(
            sof._ROLLOUT_TIMEOUT_SECONDS,
            _rollout_gate_seconds(_UPGRADE_SCRIPT, "platform-agent-gateway"),
            "the fixture waits on a warm re-template, so its ceiling should sit below the "
            "cold-boot budget the deploy workflow sanctions",
        )

    def test_fixture_budget_fits_inside_the_pipeline_step(self):
        # Parsed rather than split on the job key and regexed for the next timeout-minutes:
        # that reads a step-level timeout, or the wrong job's, without saying so.
        #
        # The budget is the reusable E2E job's, which the RC pipeline and the nightly
        # pipeline both call. Its `timeout-minutes` is an input expression, so what is
        # asserted here is the DEFAULT — the smaller of the two, and the RC pipeline's,
        # since the nightly caller raises it. A fixture that fits the default fits both.
        doc = yaml.safe_load(_E2E_RUN_WORKFLOW.read_text())
        self.assertIn("run-e2e", doc["jobs"], "the shared e2e job was renamed")
        minutes = doc[True]["workflow_call"]["inputs"]["timeout_minutes"].get("default")
        self.assertIsNotNone(minutes, "e2e-run.yml's timeout_minutes input has no default")
        job_seconds = int(minutes) * 60
        # The fixture is one part of the job, which also runs setup, two other e2e modules
        # and the scenarios. Half the job is the loosest bound worth asserting; the precise
        # arithmetic lives in the workflow comment, where it can be read next to the number.
        self.assertLess(
            sof._FIXTURE_BUDGET_SECONDS, job_seconds / 2,
            "the stockout fixture may not claim half of the E2E job's budget",
        )

    def test_every_wait_is_capped_by_the_budget(self):
        for name in ("_ROLLOUT_TIMEOUT_SECONDS",
                     "_PLUGIN_READY_TIMEOUT_SECONDS", "_SKILL_MOUNT_TIMEOUT_SECONDS",
                     "_GENERATION_STABLE_SECONDS", "_AGENT_AVAILABILITY_TIMEOUT_SECONDS",
                     "_DEGRADED_PERSISTENCE_SECONDS"):
            with self.subTest(constant=name):
                self.assertLessEqual(getattr(sof, name), sof._FIXTURE_BUDGET_SECONDS)


class WaitAgentAvailableTest(unittest.TestCase):
    """Verifies that _wait_for_agent_available checks rollout, pod readiness, skill mount, and kanban cleanup."""

    def test_ready_agent_returns_pod_name(self):
        def fake_kubectl(*args, **kwargs):
            if "rollout" in args:
                return _completed(returncode=0)
            if "exec" in args:
                # Skill probe or kanban cleanup
                return _completed(stdout="PRESENT\n")
            if "deployment" in args:
                return _completed(returncode=0)
            if "platformagent" in args:
                return _completed(stdout="/opt/data")
            return _completed(stdout=json.dumps({"items": [GatewayPodTest._pod("gw-ready")]}))

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.object(sof, "_current_revision_selector", return_value=None):
            pod = sof._wait_for_agent_available("platform-agent", "ns", timeout=10)
        self.assertEqual(pod, "gw-ready")

    def test_rollout_failure_raises(self):
        def fake_kubectl(*args, **kwargs):
            if "rollout" in args:
                return _completed(returncode=1, stderr="rollout timeout")
            if "deployment" in args:
                return _completed(returncode=0)
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl):
            with self.assertRaises(_StubFailure) as caught:
                sof._wait_for_agent_available("platform-agent", "ns", timeout=10)
        self.assertIn("rollout not ready", str(caught.exception))

    def test_unready_pod_raises_when_timeout_exhausted(self):
        def fake_kubectl(*args, **kwargs):
            if "rollout" in args:
                return _completed(returncode=0)
            if "deployment" in args:
                return _completed(returncode=0)
            return _completed(stdout=json.dumps({"items": [GatewayPodTest._pod("gw-unready", ready=False)]}))

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.object(sof, "_current_revision_selector", return_value=None), \
                mock.patch.object(sof.time, "sleep"):
            with self.assertRaises(_StubFailure) as caught:
                sof._wait_for_agent_available("platform-agent", "ns", timeout=0)
        self.assertIn("not available and ready", str(caught.exception))

    def test_slow_rollout_does_not_consume_probe_budget(self):
        probe_iterations = 0

        def fake_kubectl(*args, **kwargs):
            nonlocal probe_iterations
            if "rollout" in args:
                return _completed(returncode=0)
            if "deployment" in args:
                return _completed(returncode=0)
            if "exec" in args:
                probe_iterations += 1
                if probe_iterations >= 2:
                    return _completed(stdout="PRESENT\n")
                return _completed(stdout="ABSENT\n")
            if "platformagent" in args:
                return _completed(stdout="/opt/data")
            return _completed(stdout=json.dumps({"items": [GatewayPodTest._pod("gw-ready")]}))

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.object(sof, "_current_revision_selector", return_value=None), \
                mock.patch.object(sof.time, "sleep"):
            pod = sof._wait_for_agent_available("platform-agent", "ns", timeout=10)
        self.assertEqual(pod, "gw-ready")
        self.assertGreaterEqual(probe_iterations, 2)


class PluginSkillPathTest(unittest.TestCase):
    """Verifies that _plugin_skill_path dynamically uses targetProfile or falls back."""

    def test_explicit_target_profile(self):
        with mock.patch.object(sof, "_agent_home", return_value="/opt/data"):
            path = sof._plugin_skill_path("platform-agent", "ns", target_profile="custom")
        self.assertEqual(
            path,
            "/opt/data/profiles/custom/plugins/gkestockoutinvestigator/skills/gke-stockout-investigator/SKILL.md",
        )

    def test_empty_target_profile_uses_default_root(self):
        with mock.patch.object(sof, "_agent_home", return_value="/opt/data"):
            path = sof._plugin_skill_path("platform-agent", "ns", target_profile="")
        self.assertEqual(
            path,
            "/opt/data/plugins/gkestockoutinvestigator/skills/gke-stockout-investigator/SKILL.md",
        )

    def test_resolves_target_profile_from_cr_when_none(self):
        def fake_kubectl(*args, **kwargs):
            if "agentplugins" in args:
                return _completed(stdout="platform")
            return _completed(stdout="")

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.object(sof, "_agent_home", return_value="/opt/data"):
            path = sof._plugin_skill_path("platform-agent", "ns")
        self.assertEqual(
            path,
            "/opt/data/profiles/platform/plugins/gkestockoutinvestigator/skills/gke-stockout-investigator/SKILL.md",
        )


class ScenarioScriptsTest(unittest.TestCase):
    """Every scenario the suite parametrizes resolves to an executable script.

    test_stockout_scenario runs `_SCENARIOS_DIR / "<slug>.sh"` directly on a live cluster,
    so a missing or non-executable scenario script, a missing `lib/common.sh`, or a bad
    path lookup inside test_stockout_scenario itself would otherwise fail only in E2E.
    """

    def test_every_parametrized_scenario_has_an_executable_script(self):
        slugs = [slug for slug, _, _ in sof.STOCKOUT_SCENARIO_DEFINITIONS]
        self.assertTrue(slugs)
        for slug in slugs:
            with self.subTest(slug=slug):
                script = sof._SCENARIOS_DIR / f"{slug}.sh"
                self.assertTrue(script.is_file(), f"{script} is missing")
                self.assertTrue(os.access(script, os.X_OK), f"{script} is not executable")

    def test_stockout_scenario_invokes_each_executable_scenario_script(self):
        env = {"STOCKOUT_SCENARIOS": "all", "SKIP_STOCKOUT": "0"}
        for slug, rule, description in sof.STOCKOUT_SCENARIO_DEFINITIONS:
            with self.subTest(slug=slug):
                recorded = []

                def fake_run(cmd, **kwargs):
                    recorded.append(cmd)
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=0, stdout="investigation started: ok\n", stderr=""
                    )

                with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch.object(sof, "_kubectl", return_value=_completed(stdout='{"nvidia.com/gpu":"1"}')), \
                        mock.patch.object(sof, "_wait_for_agent_available", return_value="gw-pod"), \
                        mock.patch.object(sof, "_clean_stale_kanban_tasks", return_value=0), \
                        mock.patch.object(sof.subprocess, "run", side_effect=fake_run):
                    sof.test_stockout_scenario(
                        None, "proj-a", "cluster-1", "us-central1", "kubeagents-system",
                        slug, rule, description,
                    )
                self.assertEqual(len(recorded), 1)
                invoked = pathlib.Path(recorded[0][0])
                self.assertEqual(invoked, sof._SCENARIOS_DIR / f"{slug}.sh")
                self.assertTrue(invoked.is_file(), f"{invoked} is missing")
                self.assertTrue(os.access(invoked, os.X_OK), f"{invoked} is not executable")

    def test_the_harness_the_scenarios_source_sits_beside_them(self):
        self.assertTrue((sof._SCENARIOS_DIR / "lib" / "common.sh").is_file())

    def test_this_file_and_the_suite_load_the_same_cleanup_script(self):
        self.assertEqual(_CLEAN_SCRIPT, sof._CLEAN_KANBAN_SCRIPT)


class CleanStaleKanbanTasksTest(unittest.TestCase):
    """Verifies that _clean_stale_kanban_tasks returns archived count and handles fatal/non-fatal errors."""

    def test_clean_stale_kanban_tasks_returns_count(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(stdout="archived 2 tasks\n2\n")):
            count = sof._clean_stale_kanban_tasks("gw-pod", "ns", "gke_stockout_alerts")
        self.assertEqual(count, 2)

    def test_clean_stale_kanban_tasks_raises_on_error_when_fatal(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(returncode=1, stderr="reclaim failed")):
            with self.assertRaises(RuntimeError) as caught:
                sof._clean_stale_kanban_tasks("gw-pod", "ns", "gke_stockout_alerts", fatal=True)
        self.assertIn("Kanban cleanup failed on pod gw-pod", str(caught.exception))
        self.assertIn("reclaim failed", str(caught.exception))

    def test_clean_stale_kanban_tasks_warns_when_non_fatal(self):
        with mock.patch.object(sof, "_kubectl", return_value=_completed(returncode=1, stderr="reclaim failed")):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                count = sof._clean_stale_kanban_tasks("gw-pod", "ns", "gke_stockout_alerts", fatal=False)
            self.assertEqual(count, 0)
            self.assertEqual(len(caught), 1)
            self.assertIn("Kanban cleanup failed on pod gw-pod", str(caught[0].message))

    def test_clean_stale_kanban_tasks_loads_shared_script_with_hermes_home(self):
        recorded_args = None

        def fake_kubectl(*args, **kwargs):
            nonlocal recorded_args
            recorded_args = args
            return _completed(stdout="0\n")

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl):
            sof._clean_stale_kanban_tasks("gw-pod", "ns", "gke_stockout_alerts")
        self.assertIsNotNone(recorded_args)
        py_script = recorded_args[-2]
        self.assertIn("HERMES_HOME", py_script)
        self.assertIn("clean_stale_tasks", py_script)


class CleanStaleTasksScriptTest(unittest.TestCase):
    """Direct unit tests for the in-pod clean_stale_kanban_tasks.py script."""

    def test_clean_stale_tasks_reclaims_and_archives_matching_tasks(self):
        tasks_data = {
            "tasks": [
                {"id": "t1", "title": "gke_stockout_alerts:123", "status": "running"},
                {"id": "t2", "title": "gke_stockout_alerts:456", "status": "ready"},
                {"id": "t3", "title": "other_route:789", "status": "running"},
            ]
        }
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "ls" in cmd:
                if len([c for c in calls if "ls" in c]) == 1:
                    return _completed(stdout=json.dumps(tasks_data))
                return _completed(stdout=json.dumps({"tasks": []}))
            return _completed(stdout="")

        with mock.patch.object(csk.subprocess, "run", side_effect=fake_run):
            count = csk.clean_stale_tasks("gke_stockout_alerts")

        self.assertEqual(count, 2)
        self.assertIn(["hermes", "kanban", "reclaim", "t1"], calls)
        self.assertIn(["hermes", "kanban", "archive", "t1"], calls)
        self.assertNotIn(["hermes", "kanban", "reclaim", "t2"], calls)
        self.assertIn(["hermes", "kanban", "archive", "t2"], calls)
        self.assertNotIn(["hermes", "kanban", "reclaim", "t3"], calls)
        self.assertNotIn(["hermes", "kanban", "archive", "t3"], calls)

    def test_clean_stale_tasks_retries_transient_archive_failure(self):
        tasks_data = {
            "tasks": [
                {"id": "t1", "title": "gke_stockout_alerts:123", "status": "ready"},
            ]
        }
        archive_attempts = 0

        def fake_run(cmd, **kwargs):
            nonlocal archive_attempts
            if "ls" in cmd:
                return _completed(stdout=json.dumps(tasks_data))
            if "archive" in cmd:
                archive_attempts += 1
                if archive_attempts == 1:
                    return _completed(returncode=1, stderr="transient lock")
                return _completed(returncode=0)
            return _completed(stdout="")

        with mock.patch.object(csk.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(csk.time, "sleep"):
            count = csk.clean_stale_tasks("gke_stockout_alerts")

        self.assertEqual(count, 1)
        self.assertEqual(archive_attempts, 2)

    def test_clean_stale_tasks_returns_negative_one_on_ls_failure(self):
        with mock.patch.object(csk.subprocess, "run", return_value=_completed(returncode=1, stderr="corrupt")):
            count = csk.clean_stale_tasks("gke_stockout_alerts")
        self.assertEqual(count, -1)

    def test_clean_stale_tasks_verify_pass_warning_does_not_fail(self):
        tasks_data = {
            "tasks": [
                {"id": "t1", "title": "gke_stockout_alerts:123", "status": "ready"},
            ]
        }
        calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal calls
            calls += 1
            if "ls" in cmd:
                return _completed(stdout=json.dumps(tasks_data))
            return _completed(stdout="")

        with mock.patch.object(csk.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(csk.sys.stderr, "write") as fake_stderr:
            count = csk.clean_stale_tasks("gke_stockout_alerts")

        self.assertEqual(count, 1)
        self.assertTrue(any("warning" in str(call) for call in fake_stderr.call_args_list))


class EnsurePluginInstalledTest(unittest.TestCase):
    """Verifies that ensure_stockout_plugin_installed skips when absent and proceeds when present."""

    def test_skips_when_crd_is_absent(self):
        def fake_kubectl(*args, **kwargs):
            if "crd" in args:
                return _completed(returncode=1, stderr="crd not found")
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl):
            with self.assertRaises(_StubSkip) as caught:
                sof.ensure_stockout_plugin_installed(
                    "proj", "cluster", "us-central1", "kubeagents-system"
                )
        self.assertIn("AgentPlugin CRD", str(caught.exception))
        self.assertIn("not found on cluster", str(caught.exception))

    def test_skips_when_plugin_cr_is_absent(self):
        def fake_kubectl(*args, **kwargs):
            if "crd" in args:
                return _completed(returncode=0)
            if "agentplugins" in args:
                return _completed(returncode=1, stderr="NotFound")
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl):
            with self.assertRaises(_StubSkip) as caught:
                sof.ensure_stockout_plugin_installed(
                    "proj", "cluster", "us-central1", "kubeagents-system"
                )
        self.assertIn("is not installed", str(caught.exception))
        self.assertIn("gkestockoutinvestigator", str(caught.exception))

    def test_fails_when_plugin_cr_is_absent_and_expected(self):
        def fake_kubectl(*args, **kwargs):
            if "crd" in args:
                return _completed(returncode=0)
            if "agentplugins" in args:
                return _completed(returncode=1, stderr="NotFound")
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.dict(sof.os.environ, {"ENABLE_STOCKOUT_INVESTIGATOR": "true"}):
            with self.assertRaises(_StubFail) as caught:
                sof.ensure_stockout_plugin_installed(
                    "proj", "cluster", "us-central1", "kubeagents-system"
                )
        self.assertIn("was expected on this environment", str(caught.exception))
        self.assertIn("ENABLE_STOCKOUT_INVESTIGATOR=true", str(caught.exception))

    def test_proceeds_when_present(self):
        def fake_kubectl(*args, **kwargs):
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch("subprocess.run", return_value=_completed(returncode=0)), \
                mock.patch.object(sof, "_wait_for_plugin_ready", return_value={"spec": {"targetProfile": "platform"}}), \
                mock.patch.object(sof, "_wait_for_gateway_rollout", return_value=("deployment/platform-agent-gateway", "settled")), \
                mock.patch.object(sof, "_verify_skill_mounted", return_value="pod-gateway-xyz"), \
                mock.patch.object(sof, "_clean_stale_kanban_tasks"):
            # Proceeds cleanly through setup without skipping or failing
            sof.ensure_stockout_plugin_installed(
                "proj", "cluster", "us-central1", "kubeagents-system"
            )

    def test_suites_running_stockout_match_expected_suites_tuple(self):
        doc = yaml.safe_load(_E2E_CONFIG.read_text())
        fixture_rel = "tests/e2e/test_stockout_investigation.py"
        suites_with_stockout = {
            suite["name"]
            for suite in doc.get("suites", [])
            if fixture_rel in suite.get("tests", [])
        }
        self.assertEqual(
            suites_with_stockout,
            set(sof._EXPECTED_E2E_SUITES),
            f"Suites in {_E2E_CONFIG} listing {fixture_rel} must match "
            f"test_stockout_investigation._EXPECTED_E2E_SUITES exactly.",
        )

    def test_fails_when_plugin_cr_is_absent_and_suite_is_gating(self):
        def fake_kubectl(*args, **kwargs):
            if "crd" in args:
                return _completed(returncode=0)
            if "agentplugins" in args:
                return _completed(returncode=1, stderr="NotFound")
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl), \
                mock.patch.dict(sof.os.environ, {"E2E_SUITE": "rc", "ENABLE_STOCKOUT_INVESTIGATOR": ""}):
            with self.assertRaises(_StubFail) as caught:
                sof.ensure_stockout_plugin_installed(
                    "proj", "cluster", "us-central1", "kubeagents-system"
                )
        self.assertIn("was expected on this environment", str(caught.exception))

    def test_fails_when_crd_check_encounters_transport_error(self):
        def fake_kubectl(*args, **kwargs):
            if "crd" in args:
                return _completed(returncode=1, stderr="dial tcp 127.0.0.1:8080: connect: connection refused")
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl):
            with self.assertRaises(_StubFail) as caught:
                sof.ensure_stockout_plugin_installed(
                    "proj", "cluster", "us-central1", "kubeagents-system"
                )
        self.assertIn("Failed to reach cluster", str(caught.exception))
        self.assertIn("connection refused", str(caught.exception))

    def test_fails_when_plugin_check_encounters_transport_error(self):
        def fake_kubectl(*args, **kwargs):
            if "crd" in args:
                return _completed(returncode=0)
            if "agentplugins" in args:
                return _completed(returncode=1, stderr="Unable to connect to the server: net/http: TLS handshake timeout")
            return _completed(returncode=0)

        with mock.patch.object(sof, "_kubectl", side_effect=fake_kubectl):
            with self.assertRaises(_StubFail) as caught:
                sof.ensure_stockout_plugin_installed(
                    "proj", "cluster", "us-central1", "kubeagents-system"
                )
        self.assertIn("Failed to reach cluster", str(caught.exception))
        self.assertIn("TLS handshake timeout", str(caught.exception))


class PluginReadyStatusTest(unittest.TestCase):
    """Verifies that _wait_for_plugin_ready tolerates transient Degraded and fails on persistent Degraded."""

    def test_ready_plugin_returns_object(self):
        obj = {
            "metadata": {"generation": 3},
            "status": {"phase": "Ready", "observedGeneration": 3},
        }
        with mock.patch.object(sof, "_kubectl", return_value=_completed(stdout=json.dumps(obj))):
            res = sof._wait_for_plugin_ready("ns", time.time() + 60)
        self.assertEqual(res["status"]["phase"], "Ready")

    def test_transient_degraded_recovers_to_ready_without_failing(self):
        degraded_obj = {
            "metadata": {"generation": 2},
            "status": {
                "phase": "Degraded",
                "observedGeneration": 2,
                "conditions": [
                    {"type": "Ready", "status": "False", "reason": "ImagePullFailed", "message": "Failed to pull image xyz"}
                ],
            },
        }
        ready_obj = {
            "metadata": {"generation": 2},
            "status": {"phase": "Ready", "observedGeneration": 2},
        }
        # First poll sees transient Degraded (e.g. 429 during pull); second poll sees Ready.
        with mock.patch.object(sof, "_kubectl", side_effect=[
            _completed(stdout=json.dumps(degraded_obj)),
            _completed(stdout=json.dumps(ready_obj)),
        ]), mock.patch.object(sof.time, "sleep"):
            res = sof._wait_for_plugin_ready("ns", time.time() + 60)
        self.assertEqual(res["status"]["phase"], "Ready")

    def test_persistent_degraded_fails_with_reason_after_persistence_window(self):
        obj = {
            "metadata": {"generation": 2},
            "status": {
                "phase": "Degraded",
                "observedGeneration": 2,
                "conditions": [
                    {"type": "Ready", "status": "False", "reason": "ImagePullFailed", "message": "Failed to pull image xyz"}
                ],
            },
        }

        class _MockClock:
            def __init__(self, start: float = 100.0):
                self.cur = start
            def time(self) -> float:
                return self.cur
            def sleep(self, seconds: float) -> None:
                self.cur += seconds

        clock = _MockClock(start=100.0)
        with mock.patch.object(sof, "_kubectl", return_value=_completed(stdout=json.dumps(obj))), \
                mock.patch.object(sof.time, "time", side_effect=clock.time), \
                mock.patch.object(sof.time, "sleep", side_effect=clock.sleep):
            with self.assertRaises(_StubFail) as caught:
                sof._wait_for_plugin_ready("ns", clock.cur + 300.0)
        msg = str(caught.exception)
        self.assertIn("installation failed", msg)
        self.assertIn("phase has remained 'Degraded' for 120s", msg)
        self.assertIn("ImagePullFailed", msg)
        self.assertIn("Failed to pull image xyz", msg)


if __name__ == "__main__":
    unittest.main()
