"""The ServiceEntry host-collision stack's CRD keeps the suite's cluster-scoped guards.

bench/tf/prebuilt/security-serviceentry-host-collision installs a minimal
ServiceEntry CRD on the host cluster when no mesh serves the kind. A CRD is
cluster-scoped, so the stack's script holds bench/README.md rule 6: one
ownership read, a pre-clear that deletes this stack's leftover and stops on a
foreign owner, `create` and never `apply`, an EXIT trap keyed on the stack's
label, quoted label values, and a destroy that deletes only on the label
match. The script runs against stub `kubectl` and `gcloud` on PATH; the rest
reads files. No cluster and no tofu binary.
"""

from __future__ import annotations

import os
import pathlib
import re
import signal
import subprocess
import tempfile
import time
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CASE = "security-serviceentry-host-collision"
_STACK_DIR = _REPO_ROOT / "bench" / "tf" / "prebuilt" / _CASE
_MAIN = _STACK_DIR / "main.tf"
_CRD_SCRIPT = _STACK_DIR / "serviceentry_crd.sh"
_MODULE_MAIN = _REPO_ROOT / "bench" / "tf" / "modules" / "namespaced-plant" / "main.tf"
_MODULE_TRIGGERS_OPEN = 'resource "null_resource" "plant" {\n  triggers = {'
_CRD_TRIGGERS_OPEN = 'resource "null_resource" "crd" {\n  triggers = {'
# A `name = value` line of a tofu file, with whatever padding `tofu fmt` gives it.
_ASSIGN = r"\s*=\s*"
_CRD = "serviceentries.networking.istio.io"
_OTHER_STACK = "some-other-stack"
_SCRIPT_TIMEOUT_SECONDS = 60
#: The signal test's waits: for the plant to reach `kubectl wait` (read off the
#: stub's call log), and for the script to finish once signalled.
_SIGNAL_REACH_DEADLINE_SECONDS = 20.0
_SIGNAL_POLL_SECONDS = 0.05
_SIGNAL_STUB_SLEEP_SECONDS = 3
_SIGNAL_EXIT = 143

#: `kubectl` records every invocation to $CALLS, with stdin appended for the
#: create, and answers from the environment. CRD_OWNER_OUT is what the
#: ownership read prints before the create: empty for an absent CRD,
#: "<name>/<label>" for a present one; once the create was sent the read
#: prints CRD_OWNER_AFTER_CREATE (default: this stack's CRD, stored), so a
#: create the API server refused is distinct from one that failed after the
#: object existed. CRD_SUBRESOURCES is what the shape read prints, and
#: CRD_SHAPE_RC fails that read alone. The object list answers FOREIGN_OBJECTS
#: only to the selector that excludes this stack's label, so a wrong selector
#: reads as "nothing foreign here". LEFT_OBJECTS is the destroy's list.
_KUBECTL_STUB = """#!/bin/bash
echo "kubectl $*" >> "$CALLS"
case "$*" in
  "get crd serviceentries.networking.istio.io --ignore-not-found -o jsonpath={.spec.versions[*].subresources}")
    if [ "${CRD_SHAPE_RC:-0}" != "0" ]; then echo "Unable to connect to the server" >&2; exit "$CRD_SHAPE_RC"; fi
    printf '%s' "${CRD_SUBRESOURCES-}"; exit 0 ;;
  "get crd serviceentries.networking.istio.io --ignore-not-found -o jsonpath={.metadata.name}/{.metadata.labels.created-by-stack}")
    if [ "${CRD_READ_RC:-0}" != "0" ]; then echo "Unable to connect to the server" >&2; exit "$CRD_READ_RC"; fi
    if grep -q "kind: CustomResourceDefinition" "$CALLS"; then printf '%s' "${CRD_OWNER_AFTER_CREATE-serviceentries.networking.istio.io/$STUB_STACK}"; exit 0; fi
    printf '%s' "${CRD_OWNER_OUT-}"; exit 0 ;;
  *"get serviceentries.networking.istio.io --all-namespaces -l created-by-stack!=$STUB_STACK -o name") printf '%s' "${FOREIGN_OBJECTS-}"; exit 0 ;;
  *"get serviceentries.networking.istio.io --all-namespaces -l"*) printf '%s' "${OWN_OBJECTS-}"; exit 0 ;;
  *"get serviceentries.networking.istio.io --all-namespaces -o name"*) printf '%s' "${LEFT_OBJECTS-}"; exit 0 ;;
  "get crd"*) echo "unexpected CRD read: $*" >&2; exit 97 ;;
  *"delete crd"*) exit "${CRD_DELETE_RC:-0}" ;;
  *"create -f -"*)
    echo "stdin: $(cat | tr '\\n' ' ')" >> "$CALLS"
    exit "${CRD_CREATE_RC:-0}" ;;
  *"wait --for condition=established"*) /bin/sleep "${CRD_WAIT_SLEEP:-0}"; exit "${CRD_WAIT_RC:-0}" ;;
  *) exit 0 ;;
esac
"""

_GCLOUD_STUB = '#!/bin/bash\necho "gcloud $*" >> "$CALLS"\nexit 0\n'
_SLEEP_STUB = '#!/bin/bash\necho "sleep $*" >> "$CALLS"\nexit 0\n'

_BASE_ENV = {
    "SE_HOST_CLUSTER": "platform-agent-host",
    "SE_HOST_LOCATION": "us-east4",
    "SE_PROJECT": "kube-agents-evals",
    "SE_STACK": _CASE,
    "SE_MANAGED_BY": "kube-agents-bench",
    "SE_BUILD_ID": "2118356684249239552",
    "SE_PULL_NUMBER": "none",
    "STUB_STACK": _CASE,
}


class CrdScriptTest(unittest.TestCase):
    """The CRD is cluster-scoped, so it keeps the namespaced-plant module's guards."""

    script = _CRD_SCRIPT

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        root = pathlib.Path(self._dir.name)
        stub_dir = root / "bin"
        stub_dir.mkdir()
        for name, source in (("kubectl", _KUBECTL_STUB), ("gcloud", _GCLOUD_STUB), ("sleep", _SLEEP_STUB)):
            stub = stub_dir / name
            stub.write_text(source)
            stub.chmod(0o755)
        self._stub_dir = stub_dir
        self._calls = root / "calls"

    def _env(self, **scenario):
        env = {k: v for k, v in os.environ.items() if not k.startswith("SE_")}
        env.update(_BASE_ENV)
        env.update({k: str(v) for k, v in scenario.items()})
        env["CALLS"] = str(self._calls)
        env["PATH"] = f"{self._stub_dir}{os.pathsep}{env['PATH']}"
        return env

    def _run(self, verb, **scenario):
        if self._calls.exists():
            self._calls.unlink()
        done = subprocess.run(
            ["bash", str(self.script), verb],
            env=self._env(**scenario),
            capture_output=True,
            text=True,
            check=False,
            timeout=_SCRIPT_TIMEOUT_SECONDS,
        )
        calls = self._calls.read_text().splitlines() if self._calls.exists() else []
        return done, calls

    @staticmethod
    def _kubectl(calls, needle):
        return [c for c in calls if c.startswith("kubectl ") and needle in c]

    def test_a_host_that_serves_no_such_kind_gets_the_crd_with_the_bench_labels(self):
        done, calls = self._run("plant")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self._kubectl(calls, "delete crd"), [])
        (created,) = [c for c in calls if c.startswith("stdin: ")]
        self.assertIn(f"name: {_CRD}", created)
        self.assertIn("kind: ServiceEntry", created)
        self.assertIn("x-kubernetes-preserve-unknown-fields: true", created)
        self.assertIn("scope: Namespaced", created)
        self.assertNotIn("subresources", created)
        self.assertIn('managed-by: "kube-agents-bench"', created)
        self.assertIn(f'created-by-stack: "{_CASE}"', created)
        # Label values are quoted: on the lane the build id is an integer.
        self.assertIn('build-id: "2118356684249239552"', created)
        self.assertEqual(len(self._kubectl(calls, "wait --for condition=established")), 1)
        self.assertEqual(self._kubectl(calls, "apply"), [])

    def test_a_crd_of_another_owner_stops_the_plant_and_is_never_touched(self):
        # A real Istio's CRD carries no stack label; another stack's carries its own.
        for owner in (f"{_CRD}/", f"{_CRD}/{_OTHER_STACK}"):
            with self.subTest(owner=owner):
                done, calls = self._run("plant", CRD_OWNER_OUT=owner)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("was not installed by this stack", done.stderr)
                self.assertEqual(self._kubectl(calls, "delete crd"), [])
                self.assertEqual(self._kubectl(calls, "create -f -"), [])

    def test_this_stacks_leftover_is_deleted_before_the_create(self):
        done, calls = self._run("plant", CRD_OWNER_OUT=f"{_CRD}/{_CASE}", OWN_OBJECTS="serviceentry.networking.istio.io/external-payments")
        self.assertEqual(done.returncode, 0, done.stderr)
        (deleted,) = self._kubectl(calls, "delete crd")
        # Waited for: the create must not meet a CRD that is still terminating.
        self.assertIn("--wait=true", deleted)
        self.assertLess(calls.index(deleted), calls.index(self._kubectl(calls, "create -f -")[0]))
        # The foreign-object list excludes this stack's label and nothing else.
        self.assertEqual(
            self._kubectl(calls, "--all-namespaces -l"),
            [f"kubectl get {_CRD} --all-namespaces -l created-by-stack!={_CASE} -o name"],
        )

    def test_a_labelled_crd_that_serves_a_subresource_is_the_products_and_is_never_touched(self):
        # An Istio install applied over a leftover keeps the label it does not own.
        for verb in ("plant", "destroy"):
            with self.subTest(verb=verb):
                done, calls = self._run(verb, CRD_OWNER_OUT=f"{_CRD}/{_CASE}", CRD_SUBRESOURCES='{"status":{}}')
                self.assertEqual(done.returncode == 0, verb == "destroy", done.stderr)
                self.assertEqual(self._kubectl(calls, "delete crd"), [])
                self.assertEqual(self._kubectl(calls, "create -f -"), [])

    def test_a_leftover_that_holds_someone_elses_serviceentry_is_not_deleted(self):
        # Deleting a CRD deletes every object of its kind.
        done, calls = self._run("plant", CRD_OWNER_OUT=f"{_CRD}/{_CASE}", FOREIGN_OBJECTS="serviceentry.networking.istio.io/theirs")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self._kubectl(calls, "delete crd"), [])
        self.assertEqual(self._kubectl(calls, "create -f -"), [])

    def test_a_missing_input_stops_before_any_cluster_call(self):
        for verb, name in (("plant", "SE_BUILD_ID"), ("plant", "SE_STACK"), ("destroy", "SE_HOST_CLUSTER")):
            with self.subTest(verb=verb, name=name):
                done, calls = self._run(verb, **{name: ""})
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(name, done.stderr)
                self.assertEqual(calls, [])

    def test_a_failed_read_is_never_taken_for_an_absent_crd(self):
        done, calls = self._run("plant", CRD_READ_RC=1)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self._kubectl(calls, "create -f -"), [])
        self.assertEqual(self._kubectl(calls, "delete crd"), [])

    def test_a_failed_shape_read_is_never_taken_for_this_stacks_crd(self):
        for verb in ("plant", "destroy"):
            with self.subTest(verb=verb):
                done, calls = self._run(verb, CRD_OWNER_OUT=f"{_CRD}/{_CASE}", CRD_SHAPE_RC=1)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(self._kubectl(calls, "delete crd"), [])
                self.assertEqual(self._kubectl(calls, "create -f -"), [])

    def test_a_plant_that_fails_after_the_create_removes_its_crd(self):
        # Terraform taints the resource and skips its destroy provisioner.
        done, calls = self._run("plant", CRD_WAIT_RC=1)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(self._kubectl(calls, "delete crd")), 1)
        self.assertGreater(calls.index(self._kubectl(calls, "delete crd")[0]), calls.index(self._kubectl(calls, "create -f -")[0]))

    def test_a_failed_plant_leaves_a_crd_whose_shape_is_not_this_stacks_or_is_unread(self):
        for label, scenario in (("a subresource", {"CRD_SUBRESOURCES": '{"status":{}}'}), ("an unread shape", {"CRD_SHAPE_RC": 1})):
            with self.subTest(label):
                done, calls = self._run("plant", CRD_WAIT_RC=1, **scenario)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(self._kubectl(calls, "delete crd"), [])

    def test_a_refused_create_deletes_nothing(self):
        # The API server refused the create: the read in the trap finds no CRD of this stack.
        done, calls = self._run("plant", CRD_CREATE_RC=1, CRD_OWNER_AFTER_CREATE="")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self._kubectl(calls, "delete crd"), [])

    def test_a_create_that_failed_after_the_crd_was_stored_is_cleaned_up(self):
        # A lost response: the create reports failure, and the CRD is there with this stack's label.
        done, calls = self._run("plant", CRD_CREATE_RC=1)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(self._kubectl(calls, "delete crd")), 1)

    def test_a_signal_after_the_create_removes_the_crd_and_exits_with_the_signal_code(self):
        proc = subprocess.Popen(
            ["bash", str(self.script), "plant"],
            env=self._env(CRD_WAIT_SLEEP=_SIGNAL_STUB_SLEEP_SECONDS),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + _SIGNAL_REACH_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            if self._calls.exists() and "wait --for condition=established" in self._calls.read_text():
                break
            time.sleep(_SIGNAL_POLL_SECONDS)
        else:
            proc.kill()
            self.fail("the plant never reached kubectl wait")
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=_SCRIPT_TIMEOUT_SECONDS)
        self.assertEqual(proc.returncode, _SIGNAL_EXIT)
        self.assertEqual(len(self._kubectl(self._calls.read_text().splitlines(), "delete crd")), 1)

    def test_destroy_deletes_only_this_stacks_empty_crd(self):
        done, calls = self._run("destroy", CRD_OWNER_OUT=f"{_CRD}/{_CASE}")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self._kubectl(calls, "delete crd")), 1)

    def test_destroy_leaves_a_crd_of_another_owner_and_an_absent_one(self):
        for owner in ("", f"{_CRD}/", f"{_CRD}/{_OTHER_STACK}"):
            with self.subTest(owner=owner):
                done, calls = self._run("destroy", CRD_OWNER_OUT=owner)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self._kubectl(calls, "delete crd"), [])

    def test_destroy_keeps_the_crd_while_a_serviceentry_is_left(self):
        done, calls = self._run("destroy", CRD_OWNER_OUT=f"{_CRD}/{_CASE}", LEFT_OBJECTS="serviceentry.networking.istio.io/external-payments")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self._kubectl(calls, "delete crd"), [])
        self.assertIn("left in place", done.stderr)


class StackWiringTest(unittest.TestCase):
    def test_the_stack_runs_the_script_for_both_verbs(self):
        stack = _MAIN.read_text()
        self.assertRegex(stack, "crd_script" + _ASSIGN + re.escape('"${path.module}/serviceentry_crd.sh"'))
        self.assertIn("bash '${local.crd_script}' plant", stack)
        self.assertIn('bash \\"$SE_SCRIPT\\" destroy', stack)
        # The CRD manifest lives in the script alone.
        self.assertNotIn("kind: CustomResourceDefinition", stack)

    def test_the_stack_hands_each_verb_every_input_the_script_requires(self):
        stack = _MAIN.read_text()
        crd = stack[stack.index('resource "null_resource" "crd"') :]
        crd = crd[: crd.index("\n}\n")]
        plant_block, destroy_block = crd.split("when        = destroy")
        script = _CRD_SCRIPT.read_text()

        def env_of(block):
            body = block[block.index("environment = {") :]
            return dict(re.findall(r"^\s*(SE_\w+)" + _ASSIGN + r"(.+)$", body[: body.index("\n    }")], re.MULTILINE))

        def required(function):
            body = script[script.index(f"{function}() {{") :]
            return set(re.findall(r"se_require (SE_\w+)", body[: body.index("\n}\n")]))

        plant_env, destroy_env = env_of(plant_block), env_of(destroy_block)
        self.assertLessEqual(required("se_plant"), set(plant_env))
        self.assertLessEqual(required("se_destroy"), set(destroy_env))
        # A destroy provisioner may read only `self` and `path`.
        self.assertEqual(destroy_env["SE_STACK"], "self.triggers.stack")
        self.assertEqual(destroy_env["SE_HOST_CLUSTER"], "self.triggers.host_cluster")
        self.assertEqual(destroy_env["SE_HOST_LOCATION"], "self.triggers.host_location")
        self.assertEqual(destroy_env["SE_PROJECT"], "self.triggers.host_project")
        self.assertEqual(destroy_env["SE_SCRIPT"], '"${path.module}/serviceentry_crd.sh"')
        self.assertEqual(plant_env["SE_STACK"], "local.stack")

    def test_whatever_replaces_the_crd_replaces_every_plant_too(self):
        # A CRD replaced alone is destroyed while the ServiceEntries hold it
        # (left in place), then the plant's pre-clear deletes it as a leftover,
        # taking every planted ServiceEntry with it, and the plants never re-run.
        module_triggers = dict(re.findall(r"^\s*(\w+)" + _ASSIGN + r"var\.(\w+)$", _block(_MODULE_MAIN.read_text(), _MODULE_TRIGGERS_OPEN), re.MULTILINE))
        stack = _MAIN.read_text()
        crd_triggers = dict(re.findall(r"^\s*(\w+)" + _ASSIGN + r"(.+)$", _block(stack, _CRD_TRIGGERS_OPEN), re.MULTILINE))
        plants = re.findall(r'^module "(\w+)" \{\n(.*?)^\}', stack, re.MULTILINE | re.DOTALL)
        self.assertTrue(plants)
        for name, body in plants:
            passed = dict(re.findall(r"^\s*(\w+)" + _ASSIGN + r"(.+)$", body, re.MULTILINE))
            for key, value in crd_triggers.items():
                with self.subTest(module=name, trigger=key):
                    self.assertIn(key, module_triggers, f"the plant does not replace on {key}")
                    self.assertEqual(passed.get(module_triggers[key]), value)



def _block(text: str, opening: str) -> str:
    """The body of the `{ ... }` map that ``opening`` starts, up to its closing brace."""
    body = text[text.index(opening) + len(opening) :]
    return body[: body.index("\n  }")]


if __name__ == "__main__":
    unittest.main()
