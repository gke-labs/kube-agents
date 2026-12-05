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
    mode = os.environ.get("FAKE_MODE", "same")
    with open(os.environ["FAKE_CALLS"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "kind": obj.get("kind"), "ns": obj["metadata"].get("namespace"),
                            "generateName": obj["metadata"].get("generateName"),
                            "sa": (obj["spec"]["template"]["spec"] if obj.get("kind") == "Job" else obj["spec"]).get("serviceAccountName")}) + "\\n")
    if mode == "refuse":
        sys.stderr.write('Error from server (Forbidden): admission webhook "warden.gke.io" denied the request: no\\n'); sys.exit(1)
    if mode == "norc":
        sys.stderr.write('Error from server (Forbidden): pods "x" is forbidden: pod rejected: RuntimeClass "gvisor" not found\\n'); sys.exit(1)
    if mode == "rbac":
        sys.stderr.write('Error from server (Forbidden): jobs.batch is forbidden: User "ci" cannot create resource "jobs" in API group "batch"\\n'); sys.exit(1)
    if mode == "garbage":
        print("not json"); sys.exit(0)
    spec = obj["spec"]["template"]["spec"] if obj.get("kind") == "Job" else obj["spec"]
    meta = obj["spec"]["template"].setdefault("metadata", {}) if obj.get("kind") == "Job" else obj["metadata"]
    spec["schedulerName"] = "default-scheduler"
    for c in spec.get("containers", []):
        c.setdefault("terminationMessagePath", "/dev/termination-log")
    if obj.get("kind") == "Job":
        meta.setdefault("labels", {}).update({"batch.kubernetes.io/job-name": "x", "job-name": "x",
                                              "batch.kubernetes.io/controller-uid": "u", "controller-uid": "u"})
    if mode == "autopilot" and (meta.get("annotations") or {}).get("cluster-autoscaler.kubernetes.io/safe-to-evict") == "false":
        spec["affinity"] = json.loads(os.environ["FAKE_AFFINITY"])
        spec["containers"][0].setdefault("resources", {}).setdefault("requests", {})["cpu"] = "500m"
    if mode == "toleration":
        tol = {"key": os.environ["FAKE_TOLERATION"], "operator": "Equal", "value": "gvisor", "effect": "NoSchedule"}
        spec.setdefault("tolerations", []).append(tol)
    if mode == "autopilot-pod" and obj.get("kind") == "Pod":
        spec["schedulerName"] = "gke.io/optimize-utilization-scheduler"
        spec.setdefault("tolerations", []).append({"key": "kubernetes.io/arch", "operator": "Equal", "value": "amd64", "effect": "NoSchedule"})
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
                code = adr.main(["--namespace", "agents-ns", "--out", str(out), *args])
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
        self.assertEqual(sorted(found["changed"]), ["affinity", "resources"])
        self.assertEqual(found["changed"]["affinity"]["got"], EXTENDED_DURATION_AFFINITY)
        self.assertIn("dispatch Job: the cluster changed affinity, resources", out)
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
        self.assertEqual(code, 1)

    def test_any_other_failure_is_a_note_not_a_finding(self):
        for mode in ("norc", "rbac", "garbage"):
            with self.subTest(mode=mode):
                code, out, results = self._run("--strict", mode=mode)
                self.assertTrue(all(r["result"] == "not-checked" for r in results), results)
                self.assertIn("not checked", out)
                self.assertEqual(code, 0)

    def test_a_session_pod_toleration_beyond_the_policys_list_is_a_finding(self):
        _, _, results = self._run(mode="toleration", FAKE_TOLERATION="cloud.google.com/gke-spot")
        pods = [r for r in results if r["object"].startswith("session pod")]
        self.assertTrue(pods and all(r["result"] == "mutated" for r in pods), pods)
        self.assertTrue(all(r["changed"]["placementRuleBroken"]["got"] == ["toleration cloud.google.com/gke-spot"] for r in pods), pods)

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
        self.assertEqual(len(calls), 1 + len(json.loads(adr.SESSION_PODS_FIXTURE.read_text())))
        for call in calls:
            self.assertEqual(call["ns"], "agents-ns")
            self.assertEqual(call["generateName"], "autopilot-dry-run-")
            self.assertEqual(call["sa"], "default")
            self.assertIn("--dry-run=server", call["argv"])
            self.assertEqual(call["argv"][call["argv"].index("create"):], ["create", "--dry-run=server", "-o", "json", "-f", "-"])

    def test_the_fixtures_are_the_ones_the_operators_tests_hold_to_its_render(self):
        # The step is only as good as these files tracking the operator's render.
        go = (ROOT / "k8s-operator" / "internal" / "controller" / "a2a_dispatcher_job_policy_envtest_test.go").read_text()
        self.assertIn('filepath.Join("testdata", "a2a-dispatcher-job.json")', go)
        self.assertEqual(adr.DISPATCH_JOB_FIXTURE.name, "a2a-dispatcher-job.json")
        self.assertEqual(adr.SESSION_PODS_FIXTURE.name, "a2a-gateway-session-pods.json")


class DeployWiringTest(unittest.TestCase):
    def test_ci_deploy_runs_it_advisory_after_the_install_into_the_artifacts(self):
        text = (ROOT / "hack" / "ci-deploy.sh").read_text()
        call = 'python3 "${SCRIPT_DIR}/autopilot_dry_run.py" --namespace "${NAMESPACE}" --out "${DEPLOY_ARTIFACT_DIR}/autopilot-dry-run.json"'
        self.assertIn(call, text)
        line = next(l for l in text.splitlines() if "autopilot_dry_run.py" in l and "python3" in l)
        self.assertIn("|| ", line, "advisory: a failure never stops the deploy")
        self.assertNotIn("--strict", line)
        self.assertGreater(text.index(call), text.index("Verifying the agent has the plugins its image ships"))


if __name__ == "__main__":
    unittest.main()
