"""Unit tests for hack/check-import-walk.sh.

The script runs a real `terraform import` against full-install in CI, because
the import walk evaluates the configuration differently from a plan: a data
source with no instance in state is unknown there, so a for_each keyed on one
fails every import while plans and `terraform test` pass. These tests stub
`terraform`, so they check the script's own plumbing -- that every case runs,
that a failed import fails the script and names the case and Terraform's error,
that lifecycle.sh's import overrides are in place during the import and gone
after, and that the Google API stub answers the reads the walk makes -- not
what Terraform does. validate.yml runs the script against the real binary.
"""

import pathlib
import shutil
import subprocess
import tempfile
import unittest

from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
# Copied into a temporary root shaped like the checkout, as
# test_lifecycle_script.py copies lifecycle.sh: the script writes lifecycle.sh's
# override files beside the Terraform, and in the real tree a parallel test
# walking terraform/ could list one and find it gone.
_COPIED = (
    "hack/check-import-walk.sh",
    "terraform/examples/full-install/lifecycle.sh",
    "install.defaults.env",
)
_SCRIPT = "hack/check-import-walk.sh"
_COMPOSITION = "terraform/examples/full-install"
_OVERRIDES = (
    f"{_COMPOSITION}/providers_lifecycle_override.tf",
    "terraform/modules/kube-agents-scope-resolver/scope_resolver_lifecycle_override.tf",
)

# The stub `terraform`: `init` succeeds; `import` records its arguments, checks
# both override files exist, asks the Google API stub for a project and its
# billing info through the endpoints the script exported, and then succeeds,
# or fails with the RC pipeline's error when IMPORT_FAILS is set.
_STUB = """#!/usr/bin/env bash
case "${1:-}" in
  init) exit 0 ;;
  import)
    printf '%s\\n' "$*" >>"$RECORD"
    for override in OVERRIDES_PLACEHOLDER; do
      [[ -f "$override" ]] || { echo "Error: override $override missing during import"; exit 1; }
    done
    python3 -I -c '
import json, sys, urllib.request
base, billing = sys.argv[1], sys.argv[2]
project = json.load(urllib.request.urlopen(base + "projects/some-project"))
info = json.load(urllib.request.urlopen(billing + "projects/some-project/billingInfo"))
assert project["projectNumber"] and project["projectId"] == "some-project", project
assert info["projectId"] == "some-project", info
' "$GOOGLE_RESOURCE_MANAGER_CUSTOM_ENDPOINT" "$GOOGLE_CLOUD_BILLING_CUSTOM_ENDPOINT" || { echo "Error: stub unreachable"; exit 1; }
    if [[ -n "${IMPORT_FAILS:-}" ]]; then
      echo "Error: Invalid for_each argument"
      echo "  on ../../modules/drift-pubsub/main.tf line 437"
      exit 1
    fi
    exit 0 ;;
  *) echo "unexpected terraform invocation: $*" >&2; exit 1 ;;
esac
"""


class CheckImportWalkTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name) / "repo"
        for relative in _COPIED:
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(_REPO_ROOT / relative, target)
        (self.root / _OVERRIDES[1]).parent.mkdir(parents=True)

    def _run(self, import_fails=False):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = pathlib.Path(tmp) / "bin"
            bin_dir.mkdir()
            record = pathlib.Path(tmp) / "imports.txt"
            stub = bin_dir / "terraform"
            stub.write_text(_STUB.replace("OVERRIDES_PLACEHOLDER", " ".join(str(self.root / p) for p in _OVERRIDES)))
            stub.chmod(0o755)
            overrides = {"RECORD": str(record)}
            if import_fails:
                overrides["IMPORT_FAILS"] = "1"
            result = subprocess.run(
                ["bash", str(self.root / _SCRIPT)],
                capture_output=True,
                text=True,
                env=get_isolated_test_env(overrides=overrides, bin_dir=str(bin_dir)),
                cwd=str(self.root),
            )
            imports = record.read_text().splitlines() if record.exists() else []
            return result, imports

    def test_every_case_imports_with_drift_and_chat_on_and_passes(self):
        result, imports = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("import walk (no-scope): ok", result.stdout)
        self.assertIn("import walk (source-project-and-cross-project-chat): ok", result.stdout)
        self.assertEqual(len(imports), 2, imports)
        for line in imports:
            self.assertIn("-var=enable_drift_pubsub=true", line)
            self.assertIn("-var=enable_google_chat=true", line)
            self.assertIn("-state=", line)
            self.assertNotIn(f"-state={self.root / _COMPOSITION}", line)
        # The no-scope case is the RC pipeline's shape: no source project, so
        # the root's source-number read has no instance in state.
        self.assertNotIn("-var=scope=", imports[0])
        self.assertIn('-var=scope={projects=["import-check-source"]}', imports[1])
        self.assertIn("-var=chat_project_id=", imports[1])

    def test_a_failed_import_fails_the_check_and_names_the_case_and_the_error(self):
        result, imports = self._run(import_fails=True)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(len(imports), 2, "a failed case must not stop the others from running")
        self.assertIn("import walk (no-scope): terraform import failed", result.stderr)
        self.assertIn("Error: Invalid for_each argument", result.stderr)

    def test_the_import_overrides_are_removed_afterwards(self):
        for import_fails in (False, True):
            with self.subTest(import_fails=import_fails):
                self._run(import_fails=import_fails)
                for override in _OVERRIDES:
                    self.assertFalse((self.root / override).exists(), f"{override} left behind")


if __name__ == "__main__":
    unittest.main()
