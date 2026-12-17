"""The pool install's inputs have one source, and it writes what the provisioner wrote.

`scripts/pool_install_inputs.py` feeds both `scripts/provision_ci_pool_project.sh`
(step 2.1's terraform.tfvars) and `hack/pool_install_reconcile.py` (its targeted
plan). These tests pin the values to the block the provisioner carried before
the move plus the two stockout inputs the module got after it, run the
provisioner's own lines to see the file they write, and hold
the module's constants equal to the provisioner's and the verifier's.
"""

import importlib.util
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_MODULE_PATH = _REPO_ROOT / "scripts" / "pool_install_inputs.py"
_PROVISIONER = _REPO_ROOT / "scripts" / "provision_ci_pool_project.sh"
_VARIABLES = _REPO_ROOT / "terraform" / "examples" / "full-install" / "variables.tf"

_spec = importlib.util.spec_from_file_location("pool_install_inputs", _MODULE_PATH)
inputs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inputs)

PROJECT = "kube-agents-evals-7"
PROW_RUNNER = "serviceAccount:prowjob-default-sa@kube-agents-prow.iam.gserviceaccount.com"
NIGHTLY_RUNNER = "serviceAccount:eval-baseline-recorder@kube-agents-prow.iam.gserviceaccount.com"
# The provisioner's tfvars block as it stood before the values moved here,
# less api_server_key, and the two stockout inputs the module got after the
# move.
BEFORE_THE_MOVE = {
    "project_id": PROJECT,
    "cluster_name": "platform-agent-host",
    "location": "us-central1",
    "model_provider": "vertex_ai",
    "enable_drift_pubsub": True,
    "drift_pubsub_topic_publishers": [PROW_RUNNER, NIGHTLY_RUNNER],
    "enable_calendar_mode_advice": True,
    "enable_stockout_investigator": True,
    "stockout_pubsub_sink_test_log_only": True,
}
# The provisioner's lines that write the file: the module call through the
# api_server_key line.
_WRITE_BLOCK_RE = re.compile(r'^ *python3 "\$\{REPO_ROOT\}/scripts/pool_install_inputs\.py".*?^ *printf \'api_server_key[^\n]*\n', re.S | re.M)


def _parse_tfvars(text):
    values = {}
    for line in text.splitlines():
        key, _, value = line.partition(" = ")
        values[key] = json.loads(value)
    return values


class InputsTest(unittest.TestCase):
    def test_the_values_are_the_provisioners_block(self):
        self.assertEqual(inputs.inputs(PROJECT), BEFORE_THE_MOVE)

    def test_the_rendered_lines_read_back_as_the_values(self):
        self.assertEqual(_parse_tfvars(inputs.render_tfvars(inputs.inputs(PROJECT))), BEFORE_THE_MOVE)

    def test_no_key_is_in_the_shared_values(self):
        self.assertNotIn("api_server_key", inputs.inputs(PROJECT))

    def test_every_key_is_a_variable_the_stack_declares(self):
        declared = set(re.findall(r'^variable "([^"]+)"', _VARIABLES.read_text(), re.M))
        self.assertLessEqual(set(inputs.inputs(PROJECT)) | {inputs.KEY_API_SERVER_KEY}, declared)

    def test_the_publishers_are_the_provisioners_two_runners(self):
        script = _PROVISIONER.read_text()
        runners = tuple(re.search(rf'^{name}="([^"]+)"$', script, re.M).group(1) for name in ("PROW_RUNNER_SA", "NIGHTLY_RUNNER_SA"))
        self.assertEqual(inputs.DRIFT_TOPIC_PUBLISHERS, runners)
        self.assertEqual(re.search(r'^HOST_CLUSTER_NAME="([^"]+)"$', script, re.M).group(1), inputs.HOST_CLUSTER_NAME)
        self.assertEqual(re.search(r'^REGION="([^"]+)"$', script, re.M).group(1), inputs.DEFAULT_LOCATION)


class ProvisionerWritesTheSameFileTest(unittest.TestCase):
    def _written(self):
        block = _WRITE_BLOCK_RE.search(_PROVISIONER.read_text())
        self.assertIsNotNone(block, "the provisioner writes its tfvars from scripts/pool_install_inputs.py, then appends api_server_key")
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "terraform.tfvars"
            script = 'set -euo pipefail\nREPO_ROOT="$1"\nPROJECT_ID="$2"\nHOST_CLUSTER_NAME="platform-agent-host"\nREGION="us-central1"\nTFVARS="$3"\n' + block.group(0)
            subprocess.run(["bash", "-c", script, "bash", str(_REPO_ROOT), PROJECT, str(target)], check=True, capture_output=True, text=True, env={"PATH": "%s:/usr/bin:/bin" % pathlib.Path(sys.executable).parent})
            return target.read_text()

    def test_the_file_holds_the_block_and_a_random_key(self):
        first, second = _parse_tfvars(self._written()), _parse_tfvars(self._written())
        key = first.pop("api_server_key")
        self.assertEqual(first, BEFORE_THE_MOVE)
        self.assertRegex(key, r"^[0-9a-f]{32}$")
        self.assertNotEqual(key, second["api_server_key"], "the key is this run's own")

    def test_the_provisioner_keeps_no_second_copy_of_a_value(self):
        code = "\n".join(line for line in _PROVISIONER.read_text().splitlines() if not line.lstrip().startswith("#"))
        for key in set(BEFORE_THE_MOVE) - {"project_id"}:
            self.assertNotRegex(code, rf"(?m)^\s*{key}\s*=", f"{key} is set by scripts/pool_install_inputs.py alone")


class TargetsHashTest(unittest.TestCase):
    def _hash(self, targets="[]", allow="[]", project=PROJECT):
        with tempfile.TemporaryDirectory() as tmp:
            t, a = pathlib.Path(tmp) / "t.json", pathlib.Path(tmp) / "a.json"
            t.write_text(targets)
            a.write_text(allow)
            return inputs.targets_hash(project, t, a)

    def test_it_moves_with_each_of_its_three_inputs(self):
        base = self._hash()
        self.assertEqual(base, self._hash())
        self.assertNotEqual(base, self._hash(targets='[{"address": "x.y"}]'))
        self.assertNotEqual(base, self._hash(allow='[{"address": "x.y"}]'))
        self.assertNotEqual(base, self._hash(project="kube-agents-evals-8"))
        self.assertNotEqual(self._hash(targets="[]", allow="[1]"), self._hash(targets="[1]", allow="[]"))

    def test_the_committed_files_hash(self):
        self.assertRegex(inputs.targets_hash(PROJECT), r"^[0-9a-f]{64}$")
        self.assertEqual(inputs.targets_hash(PROJECT), inputs.targets_hash(PROJECT, tree=inputs.install_tree()))


def _hashed_paths():
    """The files this checkout's install tree hashes at HEAD."""
    out = subprocess.run(["git", "-C", str(_REPO_ROOT)] + inputs.ls_tree_args("HEAD"), capture_output=True, text=True, check=True).stdout
    paths = [entry.split("\t", 1)[1] for entry in out.split("\0") if "\t" in entry]
    return sorted(path for path in paths if inputs.is_tree_input(path))


def _listing(files):
    return "\0".join("100644 blob %s\t%s" % (blob, path) for path, blob in files.items())


class InstallTreeTest(unittest.TestCase):
    """The tracked install files the marker's hash folds in."""

    FILES = {
        "terraform/examples/full-install/main.tf": "a1",
        "terraform/examples/full-install/pool-reconcile-targets.json": "a2",
        "terraform/examples/full-install/README.md": "d1",
        "terraform/modules/drift-pubsub/main.tf": "a3",
        "hack/pool_install_reconcile.py": "a4",
        "scripts/pool_install_inputs.py": "a5",
    }

    def test_a_tf_change_under_the_modules_moves_the_tree_and_the_marker_hash(self):
        base = inputs.tree_hash(_listing(self.FILES))
        moved = inputs.tree_hash(_listing(dict(self.FILES, **{"terraform/modules/drift-pubsub/main.tf": "ff"})))
        self.assertNotEqual(base, moved)
        self.assertNotEqual(inputs.targets_hash(PROJECT, tree=base), inputs.targets_hash(PROJECT, tree=moved), "a change inside an already-listed target reaches the pool")
        self.assertEqual(inputs.targets_hash(PROJECT, tree=base), inputs.targets_hash(PROJECT, tree=base))

    def test_every_input_moves_the_tree_and_a_doc_does_not(self):
        base = inputs.tree_hash(_listing(self.FILES))
        self.assertEqual(base, inputs.tree_hash(_listing(dict(self.FILES, **{"terraform/examples/full-install/README.md": "d2"}))))
        for path in set(self.FILES) - {"terraform/examples/full-install/README.md"}:
            self.assertNotEqual(base, inputs.tree_hash(_listing(dict(self.FILES, **{path: "ff"}))), path)
        self.assertIsNone(inputs.tree_hash(""))
        self.assertIsNone(inputs.tree_hash(_listing({"docs/x.md": "d"})))

    def test_dirty_code_files_and_the_two_json_files_are_named(self):
        porcelain = "\0".join([
            " M terraform/examples/full-install/main.tf",
            "?? terraform/modules/drift-pubsub/new.tf",
            "M  hack/pool_install_reconcile.py",
            " M terraform/examples/full-install/pool-reconcile-targets.json",
            " M terraform/examples/full-install/pool-reconcile-allow.json",
            " M terraform/examples/full-install/README.md",
            "R  terraform/modules/a/renamed.tf",
            "terraform/modules/a/old.tf",
            "?? terraform/modules/a/notes.txt",
            "?? terraform/examples/full-install/extra.tf.json",
            " M terraform/examples/full-install/tftests/drift.tftest.hcl",
            "?? terraform/modules/a/tftests/new.tftest.hcl",
            "",
        ])
        self.assertEqual(
            inputs.dirty_paths(porcelain),
            [
                "hack/pool_install_reconcile.py",
                "terraform/examples/full-install/extra.tf.json",
                "terraform/examples/full-install/main.tf",
                "terraform/examples/full-install/pool-reconcile-allow.json",
                "terraform/examples/full-install/pool-reconcile-targets.json",
                "terraform/modules/a/old.tf",
                "terraform/modules/a/renamed.tf",
                "terraform/modules/drift-pubsub/new.tf",
            ],
        )
        self.assertEqual(inputs.dirty_paths(""), [])
        self.assertEqual(list(inputs.STATUS_ARGS[:2]), ["status", "--porcelain"])
        self.assertIsInstance(inputs.dirty_tree_files(), list)

    def test_the_marker_hash_and_the_plan_read_the_two_json_files_from_the_working_tree(self):
        # targets_hash takes their bytes from the files, as load_targets and
        # the allow list do; a real run refuses while either differs from HEAD.
        with tempfile.TemporaryDirectory() as tmp:
            t, a = pathlib.Path(tmp) / "t.json", pathlib.Path(tmp) / "a.json"
            t.write_text("[]")
            a.write_text("[]")
            before = inputs.targets_hash(PROJECT, t, a, tree="x")
            t.write_text('[{"address": "x.y"}]')
            self.assertNotEqual(before, inputs.targets_hash(PROJECT, t, a, tree="x"))

    def test_json_configuration_is_tree_code_and_a_terraform_test_file_is_not(self):
        for path in ("terraform/modules/a/main.tf", "terraform/modules/a/main.tf.json", "terraform/examples/full-install/x.hcl", "scripts/pool_install_inputs.py"):
            self.assertTrue(inputs.is_tree_code(path) and inputs.is_tree_input(path), path)
        for path in ("terraform/examples/full-install/tftests/drift.tftest.hcl", "terraform/modules/a/tftests/a.tftest.hcl", "terraform/modules/a/README.md", "terraform/modules/a/data.json", "terraform/modules/a/x.tftest.json"):
            self.assertFalse(inputs.is_tree_code(path) or inputs.is_tree_input(path), path)
        self.assertTrue(inputs.is_tree_input("terraform/examples/full-install/pool-reconcile-targets.json"))
        self.assertFalse(inputs.is_tree_code("terraform/examples/full-install/pool-reconcile-targets.json"))
        files = dict(self.FILES, **{"terraform/examples/full-install/tftests/drift.tftest.hcl": "t1", "terraform/modules/a/extra.tf.json": "j1"})
        base = inputs.tree_hash(_listing(files))
        self.assertEqual(base, inputs.tree_hash(_listing(dict(files, **{"terraform/examples/full-install/tftests/drift.tftest.hcl": "t2"}))), "a plan never reads a terraform test file")
        self.assertNotEqual(base, inputs.tree_hash(_listing(dict(files, **{"terraform/modules/a/extra.tf.json": "j2"}))))
        self.assertIn("terraform/examples/full-install/main.tf", _hashed_paths(), "the helper reads the real tree")
        self.assertFalse([path for path in _hashed_paths() if path.endswith(".tftest.hcl")])

    def test_the_pathspecs_match_exactly_what_the_predicate_takes(self):
        def listed(repo):
            out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--"] + inputs.tree_pathspecs(), capture_output=True, text=True, check=True).stdout
            return sorted(path for path in out.split("\0") if path)

        self.assertEqual(listed(inputs.REPO_ROOT), sorted(path for path in listed(inputs.REPO_ROOT) if inputs.is_tree_input(path)))
        self.assertEqual(set(_hashed_paths()) - set(listed(inputs.REPO_ROOT)), set(), "every hashed file matches a pathspec")
        paths = [
            "terraform/examples/full-install/main.tf",
            "terraform/examples/full-install/extra.tf.json",
            "terraform/examples/full-install/pool-reconcile-targets.json",
            "terraform/examples/full-install/pool-reconcile-allow.json",
            "terraform/examples/full-install/README.md",
            "terraform/examples/full-install/other.json",
            "terraform/examples/full-install/tftests/x.tftest.hcl",
            "terraform/examples/full-install/sub/deep/a.tf",
            "terraform/modules/m/main.tf",
            "terraform/modules/m/config.hcl",
            "terraform/modules/m/tftests/m.tftest.hcl",
            "terraform/modules/m/helper.py",
            "terraform/modules/m/notes.txt",
            "terraform/other/main.tf",
            "hack/pool_install_reconcile.py",
            "hack/other.py",
            "scripts/pool_install_inputs.py",
            "docs/x.tf",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
            for path in paths:
                (repo / path).parent.mkdir(parents=True, exist_ok=True)
                (repo / path).write_text("x\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            under = [path for path in paths if path.startswith(tuple(d + "/" for d in inputs.TREE_DIRS)) or path in inputs.TREE_FILES]
            self.assertEqual(listed(repo), sorted(path for path in under if inputs.is_tree_input(path)))
            self.assertEqual(len(listed(repo)), 10)

    def test_the_checkouts_tree_is_read_from_git_over_the_tree_paths(self):
        self.assertEqual(inputs.ls_tree_args("HEAD")[-len(inputs.TREE_PATHS):], list(inputs.TREE_PATHS))
        self.assertIn("terraform/modules", inputs.TREE_PATHS)
        self.assertIn(inputs.STACK_SUBDIR, inputs.TREE_PATHS)
        self.assertRegex(inputs.install_tree(), r"^[0-9a-f]{64}$")
        with self.assertRaises(inputs.TreeError):
            inputs.install_tree("no-such-rev-0000")
        self.assertTrue(issubclass(inputs.TreeError, OSError))


if __name__ == "__main__":
    unittest.main()
