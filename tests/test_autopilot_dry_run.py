"""hack/autopilot_dry_run.py: dry-run the rendered dispatch Job and session pods, report what the cluster rewrote.

The cluster is a stand-in kubectl on PATH. It returns the object it was sent,
or applies a mutation the test names, the way GKE Autopilot rewrites a pod
template on a server-side dry-run, or fails the way kubectl does.
"""

import copy
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hack" / "autopilot_dry_run.py"
_spec = importlib.util.spec_from_file_location("autopilot_dry_run", SCRIPT)
adr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(adr)

# What Autopilot did on a live dry-run of the dispatch Job carrying #8140's
# annotation (ka-today-2, 2026-12-05): an extended-duration node affinity and
# the worker's CPU request raised from 250m to 500m.
EXTENDED_DURATION_AFFINITY = {
    "nodeAffinity": {
        "requiredDuringSchedulingIgnoredDuringExecution": {
            "nodeSelectorTerms": [
                {"matchExpressions": [{"key": "cloud.google.com/extended-duration-pods", "operator": "In", "values": ["500m", "X"]}]}
            ]
        }
    }
}

# A stand-in kubectl: reads the object from stdin and, by FAKE_MODE, returns it
# as sent (plus the Job controller's labels and API defaults, which the step
# must ignore), rewritten as Autopilot rewrites a safe-to-evict pod, or fails.
_FAKE_KUBECTL = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys
    obj = json.load(sys.stdin)
    kind, ns = obj.get("kind"), obj["metadata"].get("namespace")
    mode = os.environ.get("FAKE_MODE", "same")
    def pod_spec(o):
        return o["spec"]["template"]["spec"] if o.get("kind") == "Job" else o["template"]["spec"] if o.get("kind") == "PodTemplate" else o["spec"]
    def pod_meta(o):
        return o["spec"]["template"].setdefault("metadata", {}) if o.get("kind") == "Job" else o["template"].setdefault("metadata", {}) if o.get("kind") == "PodTemplate" else o["metadata"]
    with open(os.environ["FAKE_CALLS"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "kind": kind, "ns": ns, "generateName": obj["metadata"].get("generateName"),
                            "sa": pod_spec(obj).get("serviceAccountName")}) + "\\n")
    if kind == "Job" and ns == os.environ.get("FAKE_DENY_NS"):
        sys.stderr.write('The jobs "x" is invalid: : ValidatingAdmissionPolicy \\'kube-agents-a2a-dispatcher-job\\' with binding \\'kube-agents-a2a-dispatcher-job\\' denied request: failed to configure binding: no params found\\n'); sys.exit(1)
    if mode == "refuse" and kind != "PodTemplate":
        sys.stderr.write('Warning: something first\\nError from server (Forbidden): admission webhook "warden.gke.io" denied the request: no\\n'); sys.exit(1)
    if mode == "norc" and kind == "Pod":
        sys.stderr.write('Error from server (Forbidden): pods "x" is forbidden: pod rejected: RuntimeClass "gvisor" not found\\n'); sys.exit(1)
    if mode == "rbac" and kind != "PodTemplate":
        sys.stderr.write('Error from server (Forbidden): jobs.batch is forbidden: User "ci" cannot create resource "jobs" in API group "batch"\\n'); sys.exit(1)
    if mode == "garbage":
        print("not json"); sys.exit(0)
    spec, meta = pod_spec(obj), pod_meta(obj)
    # API defaulting, the same for a Job's template and a PodTemplate.
    for c in spec.get("containers", []):
        c.setdefault("terminationMessagePath", "/dev/termination-log")
    if kind == "Job":
        meta.setdefault("labels", {}).update({"batch.kubernetes.io/job-name": "x", "job-name": "x",
                                              "batch.kubernetes.io/controller-uid": "u", "controller-uid": "u"})
        if mode == "autopilot" and (meta.get("annotations") or {}).get("cluster-autoscaler.kubernetes.io/safe-to-evict") == "false":
            spec["affinity"] = json.loads(os.environ["FAKE_AFFINITY"])
            spec["containers"][0].setdefault("resources", {}).setdefault("requests", {})["cpu"] = "500m"
        if mode == "job-volume":
            spec.setdefault("volumes", []).append({"name": "injected", "emptyDir": {}})
        if mode == "both-selector":
            spec["nodeSelector"] = {"cloud.google.com/compute-class": "general"}
    if mode == "both-selector" and kind == "PodTemplate":
        spec["nodeSelector"] = {"cloud.google.com/compute-class": "general"}
    if kind == "Pod":
        if mode == "toleration":
            spec.setdefault("tolerations", []).append({"key": os.environ["FAKE_TOLERATION"], "operator": "Equal", "value": "gvisor", "effect": "NoSchedule"})
        if mode == "autopilot-pod":
            spec["schedulerName"] = "gke.io/optimize-utilization-scheduler"
            spec.setdefault("tolerations", []).append({"key": "kubernetes.io/arch", "operator": "Equal", "value": "amd64", "effect": "NoSchedule"})
        if mode == "compute-class":
            spec["nodeSelector"] = {"cloud.google.com/compute-class": "general"}
        if mode == "gvisor-selector":
            spec["nodeSelector"] = {"sandbox.gke.io/runtime": "gvisor"}
    obj["metadata"]["name"] = "autopilot-dry-run-abcde"
    print(json.dumps(obj))
""")



class DryRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        kubectl = self.tmp / "kubectl"
        kubectl.write_text(_FAKE_KUBECTL)
        kubectl.chmod(0o755)
        self.calls = self.tmp / "calls"
        self.env = {"PATH": f"{self.tmp}:{os.environ['PATH']}", "FAKE_CALLS": str(self.calls),
                    "FAKE_AFFINITY": json.dumps(EXTENDED_DURATION_AFFINITY)}

    def _run(self, *args, mode="same", job=None, **env):
        fixture_dir = self.tmp / "fixtures"
        fixture_dir.mkdir(exist_ok=True)
        job_path = fixture_dir / "job.json"
        job_path.write_text(json.dumps(job if job is not None else json.loads(adr.DISPATCH_JOB_FIXTURE.read_text())))
        out = self.tmp / "out.json"
        environ = {**os.environ, **self.env, "FAKE_MODE": mode, **env}
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch.object(adr, "DISPATCH_JOB_FIXTURE", job_path):
            import contextlib, io
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = adr.main(["--namespace", "agents-ns", "--profiles-namespace", "agents-ns-profiles", "--out", str(out), *args])
        return code, buf.getvalue(), json.loads(out.read_text())

    @staticmethod
    def _job_with(annotations):
        job = json.loads(adr.DISPATCH_JOB_FIXTURE.read_text())
        meta = job["spec"]["template"].setdefault("metadata", {})
        meta["annotations"] = annotations
        if not annotations:
            meta.pop("annotations")
        return job

    def _job(self, results):
        return next(r for r in results if r["object"] == "dispatch Job")

    def test_an_object_the_cluster_leaves_alone_is_unchanged(self):
        code, out, results = self._run()
        self.assertEqual(code, 0)
        self.assertTrue(all(r["result"] == "unchanged" for r in results), results)
        # The Job controller's labels and API defaults are not changes.
        self.assertIn("0 finding(s)", out)

    def test_the_8140_template_on_autopilot_is_a_finding_naming_the_fields(self):
        job = self._job_with({"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"})
        code, out, results = self._run(mode="autopilot", job=job)
        found = self._job(results)
        self.assertEqual(found["result"], "mutated")
        self.assertEqual(sorted(found["changed"]), ["placementRuleBroken", "podSpecNotEqual"])
        self.assertEqual(found["changed"]["placementRuleBroken"], ["affinity"])
        self.assertIn("affinity", found["changed"]["podSpecNotEqual"])
        self.assertIn("containers[0].resources.requests.cpu", found["changed"]["podSpecNotEqual"])
        self.assertEqual(found["namespace"], "agents-ns-profiles")
        self.assertIn("dispatch Job: the cluster changed placementRuleBroken, podSpecNotEqual", out)
        self.assertEqual(code, 0, "advisory unless --strict")
        code, _, _ = self._run("--strict", mode="autopilot", job=job)
        self.assertEqual(code, 1)

    def test_the_template_before_8140_on_autopilot_is_unchanged(self):
        code, _, results = self._run("--strict", mode="autopilot", job=self._job_with({}))
        self.assertEqual(self._job(results)["result"], "unchanged")
        self.assertEqual(code, 0)

    def test_a_refusal_by_admission_is_a_finding(self):
        code, out, results = self._run("--strict", mode="refuse")
        self.assertTrue(all(r["result"] == "refused" for r in results))
        self.assertIn("the cluster refused it", out)
        # The error line, not the warning kubectl printed before it.
        self.assertTrue(all(r["detail"].startswith("Error from server") for r in results), results)
        self.assertEqual(code, 1)

    def test_any_other_failure_is_a_note_not_a_finding(self):
        for mode in ("norc", "rbac", "garbage"):
            with self.subTest(mode=mode):
                code, out, results = self._run("--strict", mode=mode)
                self.assertTrue(all(r["result"] in ("not-checked", "unchanged") for r in results), results)
                self.assertTrue(any(r["result"] == "not-checked" for r in results), results)
                self.assertIn("not checked", out)
                self.assertEqual(code, 0)

    def test_a_session_pod_toleration_beyond_the_policys_list_is_a_finding(self):
        _, _, results = self._run(mode="toleration", FAKE_TOLERATION="cloud.google.com/gke-spot")
        pods = [r for r in results if r["object"].startswith("session pod")]
        self.assertTrue(pods and all(r["result"] == "mutated" for r in pods), pods)
        self.assertTrue(all(r["changed"]["placementRuleBroken"] == ["toleration cloud.google.com/gke-spot"] for r in pods), pods)

    def test_the_sandbox_toleration_is_allowed_only_under_gvisor(self):
        _, _, results = self._run(mode="toleration", FAKE_TOLERATION="sandbox.gke.io/runtime")
        by = {r["object"]: r["result"] for r in results if r["object"].startswith("session pod")}
        self.assertEqual(by["session pod gvisor"], "unchanged")
        self.assertEqual(by["session pod plain"], "mutated")

    def test_autopilots_scheduler_and_arch_toleration_on_a_session_pod_keep_the_rule(self):
        # What Autopilot did to every session pod on ka-today-2: the policy allows both.
        _, _, results = self._run(mode="autopilot-pod")
        pods = [r for r in results if r["object"].startswith("session pod")]
        self.assertTrue(pods and all(r["result"] == "unchanged" for r in pods), pods)

    def test_each_object_is_created_fresh_in_the_namespace_as_its_default_account(self):
        self._run()
        calls = [json.loads(l) for l in self.calls.read_text().splitlines()]
        self.assertEqual(len(calls), 2 + len(json.loads(adr.SESSION_PODS_FIXTURE.read_text())))
        jobs = [c for c in calls if c["kind"] == "Job"]
        templates = [c for c in calls if c["kind"] == "PodTemplate"]
        pods = [c for c in calls if c["kind"] == "Pod"]
        self.assertEqual([c["ns"] for c in jobs + templates], ["agents-ns-profiles", "agents-ns-profiles"])
        self.assertTrue(all(c["ns"] == "agents-ns" for c in pods))
        for call in calls:
            self.assertEqual(call["generateName"], "autopilot-dry-run-")
            self.assertEqual(call["sa"], "default")
            self.assertIn("--dry-run=server", call["argv"])
            self.assertEqual(call["argv"][call["argv"].index("create"):], ["create", "--dry-run=server", "-o", "json", "-f", "-"])
            self.assertIn("--request-timeout=30s", call["argv"])

    def test_the_fixtures_are_the_ones_the_operators_tests_hold_to_its_render(self):
        # The step is only as good as these files tracking the operator's render.
        dispatch = (ROOT / "a2a" / "dispatch" / "kubejobs_test.go").read_text()
        self.assertIn('"internal", "controller", "testdata", "a2a-dispatcher-job.json"', dispatch)
        gateway = (ROOT / "a2a" / "gateway" / "session_pod_admission_fixture_test.go").read_text()
        self.assertIn("a2a-gateway-session-pods.json", gateway)
        self.assertEqual(adr.DISPATCH_JOB_FIXTURE.name, "a2a-dispatcher-job.json")
        self.assertEqual(adr.SESSION_PODS_FIXTURE.name, "a2a-gateway-session-pods.json")

    def test_any_part_of_the_jobs_pod_spec_the_cluster_changes_is_a_finding(self):
        # The policy holds the whole pod spec equal to the defaulted template, not a field list.
        _, _, results = self._run(mode="job-volume")
        found = self._job(results)
        self.assertEqual(found["result"], "mutated")
        self.assertEqual(found["changed"]["podSpecNotEqual"], ["volumes"])

    def test_a_rewrite_of_both_job_and_template_still_breaks_the_placement_rule(self):
        _, _, results = self._run(mode="both-selector")
        found = self._job(results)
        self.assertEqual(found["changed"], {"placementRuleBroken": ["nodeSelector"]})

    def test_with_no_job_templates_in_the_profiles_namespace_the_job_falls_back(self):
        code, out, results = self._run("--strict", FAKE_DENY_NS="agents-ns-profiles")
        found = self._job(results)
        self.assertEqual(found["namespace"], "agents-ns")
        self.assertEqual(found["result"], "unchanged")
        self.assertIn("the dispatcher Job policy has no templates here", out)
        self.assertEqual(code, 0)

    def test_a_compute_class_selector_on_a_session_pod_is_a_finding(self):
        _, _, results = self._run(mode="compute-class")
        pods = [r for r in results if r["object"].startswith("session pod")]
        self.assertTrue(all(r["changed"]["placementRuleBroken"] == ["nodeSelector cloud.google.com/compute-class"] for r in pods), pods)

    def test_the_sandbox_selector_is_allowed_only_under_gvisor(self):
        _, _, results = self._run(mode="gvisor-selector")
        by = {r["object"]: r["result"] for r in results if r["object"].startswith("session pod")}
        self.assertEqual(by["session pod gvisor"], "unchanged")
        self.assertEqual(by["session pod plain"], "mutated")

    def test_an_odd_reply_costs_only_its_own_object(self):
        with mock.patch.object(adr, "job_findings", side_effect=KeyError("spec")):
            _, out, results = self._run()
        self.assertEqual(self._job(results)["result"], "not-checked")
        self.assertTrue(all(r["result"] == "unchanged" for r in results if r["object"] != "dispatch Job"))


class DeployWiringTest(unittest.TestCase):
    def test_ci_deploy_runs_it_advisory_after_the_install_into_the_artifacts(self):
        text = (ROOT / "hack" / "ci-deploy.sh").read_text()
        call = 'python3 "${SCRIPT_DIR}/autopilot_dry_run.py" --namespace "${NAMESPACE}" --profiles-namespace "${NAMESPACE}${PROFILES_NAMESPACE_SUFFIX}" --out "${DEPLOY_ARTIFACT_DIR}/autopilot-dry-run.json"'
        self.assertIn(call, text)
        line = next(l for l in text.splitlines() if "autopilot_dry_run.py" in l and "python3" in l)
        self.assertIn("|| ", line, "advisory: a failure never stops the deploy")
        self.assertNotIn("--strict", line)
        self.assertGreater(text.index(call), text.index("Verifying the agent has the plugins its image ships"))


if __name__ == "__main__":
    unittest.main()
