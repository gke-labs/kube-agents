"""The installers pin kubectl and helm to the install's cluster for the whole run.

`isolate_kubeconfig` (scripts/installer/installer_common.sh) copies the
install's context into a private kubeconfig and exports KUBECONFIG to it, so a
second session that moves the shared kubeconfig's current context mid-run
cannot redirect this run's unpinned kubectl and helm calls to another cluster.
"""

import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

import yaml

from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_INSTALLER_COMMON = _REPO_ROOT / "scripts" / "installer" / "installer_common.sh"

_PRINT_STUBS = """
print_info() { :; }
print_success() { :; }
print_warning() { :; }
print_error() { echo "ERROR: $*" >&2; }
"""

# What gke_context_name() builds from the coordinates _run exports.
_OURS = "gke_test-project_us-central1_test-cluster"
_OTHER = "gke_other-project_us-central1_other-cluster"


# Loopback ports nothing listens on: the gcloud SDK's kubectl dispatcher asks the
# server for its version, and a refused connection answers at once.
def _kubeconfig(current):
    def entry(name, server):
        return (
            {"name": name, "cluster": {"server": server}},
            {"name": name, "context": {"cluster": name, "user": name}},
            {"name": name, "user": {"token": "test-token"}},
        )

    ours = entry(_OURS, "https://127.0.0.1:1")
    other = entry(_OTHER, "https://127.0.0.1:2")
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [ours[0], other[0]],
        "contexts": [ours[1], other[1]],
        "users": [ours[2], other[2]],
        "current-context": current,
    }


@unittest.skipUnless(shutil.which("kubectl"), "kubectl is not installed")
class IsolateKubeconfigTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name) / "home"
        self.run_tmp = pathlib.Path(self._tmp.name) / "tmp"
        (self.home / ".kube").mkdir(parents=True)
        self.run_tmp.mkdir()
        self.shared = self.home / ".kube" / "config"
        self.extra_env = {}

    def tearDown(self):
        self._tmp.cleanup()

    def _write_shared(self, current):
        self.shared.write_text(yaml.safe_dump(_kubeconfig(current)))

    def _run(self, script):
        env = get_isolated_test_env(
            overrides={
                "HOME": str(self.home),
                "TMPDIR": str(self.run_tmp),
                "PROJECT_ID": "test-project",
                "CLUSTER_NAME": "test-cluster",
                "REGION": "us-central1",
            },
        )
        env.pop("KUBECONFIG", None)
        env.pop("KUBE_AGENTS_RUN_KUBECONFIG_DIR", None)
        env.update(self.extra_env)
        body = f'set -u\n{_PRINT_STUBS}\nsource "{_INSTALLER_COMMON}"\n{script}'
        return subprocess.run(
            ["bash", "-c", body], capture_output=True, text=True, env=env, cwd=str(_REPO_ROOT)
        )

    def _run_dirs(self):
        return list(self.run_tmp.glob("kube-agents-kubeconfig.*"))

    def test_a_context_switch_in_the_shared_kubeconfig_does_not_move_the_run(self):
        # The shared file points elsewhere already, as after another session's
        # get-credentials; the run still lands on its own cluster.
        self._write_shared(_OTHER)
        proc = self._run(
            f"""
            isolate_kubeconfig || exit 9
            echo "before=$(kubectl config current-context)"
            kubectl config use-context {_OTHER} --kubeconfig "$HOME/.kube/config" >/dev/null
            kubectl config delete-context {_OURS} --kubeconfig "$HOME/.kube/config" >/dev/null
            echo "after=$(kubectl config current-context)"
            echo "contexts=$(kubectl config get-contexts -o name | tr '\\n' ' ')"
            echo "kubeconfig=$KUBECONFIG"
            """
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"before={_OURS}", proc.stdout)
        self.assertIn(f"after={_OURS}", proc.stdout)
        self.assertIn(f"contexts={_OURS} \n", proc.stdout)
        self.assertNotIn(str(self.home), proc.stdout.split("kubeconfig=")[1])

    def test_the_private_copy_is_owner_only_and_leaves_the_shared_file_alone(self):
        self._write_shared(_OTHER)
        before = self.shared.read_bytes()
        proc = self._run('isolate_kubeconfig || exit 9; echo "kubeconfig=$KUBECONFIG"')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        private = pathlib.Path(proc.stdout.split("kubeconfig=")[1].strip())
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(private.parent.stat().st_mode), 0o700)
        self.assertEqual(private.parent.parent, self.run_tmp)
        self.assertEqual(self.shared.read_bytes(), before)
        doc = yaml.safe_load(private.read_text())
        self.assertEqual(doc["current-context"], _OURS)
        self.assertEqual([c["name"] for c in doc["clusters"]], [_OURS])

    def test_nothing_reaches_stdout_or_stderr(self):
        self._write_shared(_OURS)
        proc = self._run("isolate_kubeconfig || exit 9")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")

    def test_remove_run_kubeconfig_deletes_the_private_copy(self):
        self._write_shared(_OURS)
        proc = self._run("isolate_kubeconfig || exit 9; remove_run_kubeconfig; echo rc=$?")
        self.assertIn("rc=0", proc.stdout, proc.stderr)
        self.assertEqual(self._run_dirs(), [])

    def test_an_exit_trap_removes_it_when_the_run_fails(self):
        self._write_shared(_OURS)
        proc = self._run("trap remove_run_kubeconfig EXIT; isolate_kubeconfig || exit 9; exit 3")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertEqual(self._run_dirs(), [])

    def test_a_second_fetch_reuses_the_one_directory(self):
        self._write_shared(_OURS)
        proc = self._run(
            'isolate_kubeconfig || exit 9; first="$KUBECONFIG"\n'
            'isolate_kubeconfig || exit 8; [ "$first" = "$KUBECONFIG" ] && echo same'
        )
        self.assertIn("same", proc.stdout, proc.stderr)
        self.assertEqual(len(self._run_dirs()), 1)

    def test_a_missing_context_fails_and_changes_nothing(self):
        # get-credentials failed: the shared file has no context for this cluster.
        self.shared.write_text(
            yaml.safe_dump({**_kubeconfig(_OTHER), "contexts": [_kubeconfig(_OTHER)["contexts"][1]]})
        )
        proc = self._run('isolate_kubeconfig; echo "rc=$? kubeconfig=${KUBECONFIG:-unset}"')
        self.assertIn("rc=1 kubeconfig=unset", proc.stdout, proc.stderr)
        self.assertEqual(self._run_dirs(), [])

    def test_an_empty_copy_fails_and_leaves_no_directory(self):
        # A kubectl that answers every call with success and no output.
        stub_bin = pathlib.Path(self._tmp.name) / "bin"
        stub_bin.mkdir()
        stub = stub_bin / "kubectl"
        stub.write_text("#!/usr/bin/env bash\nexit 0\n")
        stub.chmod(0o755)
        self._write_shared(_OURS)
        proc = self._run(
            f'PATH="{stub_bin}:$PATH"\n'
            'isolate_kubeconfig; echo "rc=$? kubeconfig=${KUBECONFIG:-unset} dir=${KUBE_AGENTS_RUN_KUBECONFIG_DIR:-none}"'
        )
        self.assertIn("rc=1 kubeconfig=unset dir=none", proc.stdout, proc.stderr)
        self.assertEqual(self._run_dirs(), [])

    def test_a_directory_named_by_the_environment_is_neither_written_nor_removed(self):
        foreign = pathlib.Path(self._tmp.name) / "someone-elses-dir"
        foreign.mkdir()
        (foreign / "keep").write_text("x")
        self.extra_env = {"KUBE_AGENTS_RUN_KUBECONFIG_DIR": str(foreign)}
        self._write_shared(_OURS)
        proc = self._run('isolate_kubeconfig || exit 9; echo "kubeconfig=$KUBECONFIG"; remove_run_kubeconfig')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(str(foreign), proc.stdout)
        self.assertEqual(sorted(p.name for p in foreign.iterdir()), ["keep"])
        self.assertEqual(self._run_dirs(), [])

    def test_a_second_source_keeps_the_first_copy_removable(self):
        self._write_shared(_OURS)
        proc = self._run(f'isolate_kubeconfig || exit 9\nsource "{_INSTALLER_COMMON}"\nremove_run_kubeconfig')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._run_dirs(), [])


class EveryCredentialFetchIsIsolatedTest(unittest.TestCase):
    """Each `gcloud container clusters get-credentials` an installer runs is
    followed by isolate_kubeconfig, before any other command."""

    _SCRIPTS = ("install.sh", "upgrade.sh", "scripts/installer/installer_common.sh")
    _FETCH = re.compile(r"^\s*gcloud container clusters get-credentials\b")

    def _fetches(self, rel):
        lines = (_REPO_ROOT / rel).read_text().splitlines()
        for i, line in enumerate(lines):
            if not self._FETCH.match(line):
                continue
            j = i
            while lines[j].rstrip().endswith("\\"):
                j += 1
            k = j + 1
            while lines[k].strip().startswith("#") or not lines[k].strip():
                k += 1
            yield i + 1, lines[k].strip()

    def test_every_fetch_is_followed_by_isolate_kubeconfig(self):
        found = 0
        for rel in self._SCRIPTS:
            for lineno, nxt in self._fetches(rel):
                found += 1
                with self.subTest(script=rel, line=lineno):
                    self.assertRegex(nxt, r"^(if ! (declare -F )?)?isolate_kubeconfig\b")
        # install.sh 3, upgrade.sh 1, installer_common.sh 1: a parser that
        # finds none would pass vacuously.
        self.assertGreaterEqual(found, 5)

    def test_upgrade_refuses_to_continue_without_its_context(self):
        src = (_REPO_ROOT / "upgrade.sh").read_text()
        self.assertRegex(src, r"elif ! isolate_kubeconfig; then\n\s*print_error [^\n]*\n\s*exit 1")

    def test_upgrade_runs_over_an_older_tree_without_the_helper(self):
        # upgrade.sh sources the target revision's helpers; an older tree has no
        # isolate_kubeconfig, and that must not read as a missing context.
        src = (_REPO_ROOT / "upgrade.sh").read_text()
        self.assertRegex(src, r"if ! declare -F isolate_kubeconfig >/dev/null; then\n\s*print_warning ")

    def test_install_and_upgrade_remove_the_copy_on_exit(self):
        install = (_REPO_ROOT / "install.sh").read_text()
        for trap in re.findall(r"^\s*trap .* EXIT$", install, re.M):
            with self.subTest(trap=trap):
                self.assertIn("remove_run_kubeconfig", trap)
        self.assertNotRegex(install, r"(?m)^\s*trap - EXIT")
        for rel in ("upgrade.sh", "uninstall.sh"):
            with self.subTest(script=rel):
                src = (_REPO_ROOT / rel).read_text()
                cleanup = re.search(r"(?ms)^cleanup\(\) \{\n.*?^\}", src).group(0)
                self.assertIn("declare -F remove_run_kubeconfig", cleanup)
                self.assertRegex(src, r"(?m)^trap cleanup EXIT$")


if __name__ == "__main__":
    unittest.main()
