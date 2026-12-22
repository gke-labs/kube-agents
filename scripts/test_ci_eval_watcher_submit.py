"""The per-case triage watchers' submit switch in hack/ci-eval-pr.sh, against its real text.

A case that declares `watcher_submit: true` runs alone, after every other phase,
between a helm upgrade that turns the switch on and its restore. The shell
functions are lifted out of the script and run with the helper stubbed, as
test_ci_eval_scope_hold.py does; bench/tests/test_watcher_submit.py covers the
helper itself. The release carries credentials, so the last tests pin the one
helm write the runner makes and the reads it may make, by grep.
"""

import ast
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

from test_ci_eval_fanout import lifted, lifted_constant

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
CI_ENV = REPO_ROOT / "hack" / "ci-env.sh"
DEPLOY = REPO_ROOT / "hack" / "ci-deploy.sh"
HELPER = REPO_ROOT / "bench" / "kube_agents_bench" / "watcher_submit.py"

ENV = textwrap.dedent(
    f"""\
    SCRIPT_DIR="{REPO_ROOT / "hack"}"
    PROJECT_ID=pool-1
    AGENT_CLUSTER_CONTEXT=gke_pool-1_us-central1_platform-agent-host
    TARGET_NAMESPACE=kubeagents-system
    AGENT_SERVICE_NAME=platform-agent
    """
)

FUNCTIONS = ["scope_exclude_target", "watcher_submit_apply", "watcher_submit_restore"]


def run_bash(body: str, cwd: str = ".") -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", "set -uo pipefail\n" + body], cwd=cwd, capture_output=True, text=True, check=False)


def helper_stub(rc: int) -> str:
    """watcher_submit_helper that logs its arguments to ./calls and exits `rc`."""
    return f'watcher_submit_helper() {{ printf "%s\\n" "$*" >> calls; return {rc}; }}'


def code_lines(path: pathlib.Path) -> list[str]:
    """The script's lines with comments and blank lines dropped."""
    return [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.lstrip().startswith("#")]


class UnitPhaseTest(unittest.TestCase):
    def phase(self, name: str) -> str:
        body = "\n".join(
            [
                lifted("unit_phase"),
                "WATCHER_SUBMIT_NAMES=switch,switch-held",
                "SCOPE_EXCLUDE_NAMES=",
                "SCOPE_HOLD_NAMES=held,switch-held",
                "INJECT_LANE_REQUESTING=writer,switch",
                "STOPPED_ASK_CASES=",
                "WRITES_ALONE_CASES=",
                "CLUSTER_STACK_NAMES=switch,cluster",
                f"unit_phase {name}",
            ]
        )
        return run_bash(body).stdout.strip()

    def test_a_switching_case_is_phase_4_whatever_else_it_declares(self):
        self.assertEqual(self.phase("switch"), "4")
        self.assertEqual(self.phase("switch-held"), "4")
        self.assertEqual(self.phase("held"), "2")
        self.assertEqual(self.phase("cluster"), "3")
        self.assertEqual(self.phase("switc"), "0")


class ApplyRestoreTest(unittest.TestCase):
    def run_functions(self, rc: int, call: str) -> tuple[subprocess.CompletedProcess, list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            body = "\n".join(
                [ENV, lifted_constant("EVAL_WATCHER_SUBMIT_EXIT_UNSUPPORTED"), *map(lifted, FUNCTIONS), helper_stub(rc), call]
            )
            result = run_bash(body, tmp)
            calls = pathlib.Path(tmp) / "calls"
            return result, calls.read_text().splitlines() if calls.exists() else []

    def test_a_switch_in_effect_runs_the_case(self):
        result, calls = self.run_functions(0, "watcher_submit_apply case-x; echo rc=$?")
        self.assertIn("rc=0", result.stdout, result.stderr)
        self.assertEqual(calls, ["apply"])

    def test_an_install_that_cannot_express_it_runs_the_case_as_it_is(self):
        result, _ = self.run_functions(3, "watcher_submit_apply case-x; echo rc=$?")
        self.assertIn("rc=0", result.stdout, result.stderr)
        self.assertIn("runs on the install as it is", result.stdout)

    def test_a_switch_that_did_not_take_effect_stops_the_case(self):
        result, _ = self.run_functions(1, "watcher_submit_apply case-x; echo rc=$?")
        self.assertIn("rc=1", result.stdout)
        self.assertIn("did not take effect", result.stderr)

    def test_a_context_that_does_not_name_the_project_is_not_switched(self):
        result, calls = self.run_functions(0, "AGENT_CLUSTER_CONTEXT=gke_other_us-central1_host; watcher_submit_apply case-x; echo rc=$?")
        self.assertIn("rc=1", result.stdout)
        self.assertEqual(calls, [])

    def test_every_restore_runs_the_helper(self):
        _, calls = self.run_functions(0, "watcher_submit_restore lease; watcher_submit_restore exit; watcher_submit_restore case-x")
        self.assertEqual(calls, ["restore", "restore", "restore"])

    def test_a_failed_restore_is_an_error(self):
        result, _ = self.run_functions(1, "watcher_submit_restore lease; echo rc=$?")
        self.assertIn("rc=1", result.stdout)
        self.assertIn("could not be turned off and read back clear", result.stderr)


class WiringTest(unittest.TestCase):
    text = SCRIPT.read_text(encoding="utf-8")

    def test_the_lease_restore_stops_the_run_on_a_failure(self):
        block = self.text[self.text.index('watcher_submit_restore "lease" ||') :][:400]
        self.assertIn("exit 1", block)

    def test_the_exit_trap_restores(self):
        self.assertIn('declare -F watcher_submit_restore >/dev/null && watcher_submit_restore "exit"', self.text)

    def test_a_case_restore_that_fails_stops_the_run(self):
        block = self.text[self.text.index('watcher_submit_restore "${WATCHER_CASE}" ||') :][:300]
        self.assertIn("exit 1", block)

    def test_phase_4_runs_after_every_other_phase(self):
        loop = self.text.index('for WATCHER_CASE in ${WATCHER_SUBMIT_LINES[@]')
        for earlier in (
            'launch_units "${UNIT_QUEUE}"',
            'launch_units "${UNIT_QUEUE_WRITERS}"',
            "for SCOPE_LINE in ${SCOPE_EXCLUDE_LINES[@]",
            "for SCOPE_LINE in ${SCOPE_HOLD_LINES[@]",
            'launch_units "${UNIT_QUEUE_CLUSTER}"',
        ):
            with self.subTest(earlier=earlier):
                self.assertLess(self.text.index(earlier), loop)
        self.assertLess(loop, self.text.index("\nstop_chain_audits_watch\n"))

    def test_the_units_are_counted(self):
        launch = self.text[self.text.index('profile_begin "task fan-out:') :].splitlines()[0]
        self.assertIn("WATCHER_TOTAL", launch)
        self.assertIn("WATCHER_TOTAL", self.text[self.text.index("DEFERRED_UNIT_SEQ_BASE=") :].splitlines()[0])


class ReleaseInSteppingTest(unittest.TestCase):
    """The names the deploy and the toggle share, kept in step."""

    def test_the_release_is_the_one_the_deploy_installs(self):
        deploy = re.search(r'^readonly HELM_RELEASE_NAME="([^"]+)"$', DEPLOY.read_text(encoding="utf-8"), re.MULTILINE)
        runner = re.search(r'^readonly EVAL_HELM_RELEASE_NAME="([^"]+)"$', SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertIsNotNone(deploy)
        self.assertIsNotNone(runner)
        self.assertEqual(deploy.group(1), runner.group(1))

    def test_the_description_prefix_is_the_helpers(self):
        shell = re.search(r'^readonly CHART_DIGEST_DESCRIPTION_PREFIX="([^"]+)"$', CI_ENV.read_text(encoding="utf-8"), re.MULTILINE)
        python = re.search(r'^DESCRIPTION_PREFIX = "([^"]+)"$', HELPER.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertIsNotNone(shell)
        self.assertIsNotNone(python)
        self.assertEqual(shell.group(1), python.group(1))

    def test_the_deploy_stamps_the_digest_on_its_install(self):
        text = DEPLOY.read_text(encoding="utf-8")
        install = text[text.index('helm upgrade --install "${HELM_RELEASE_NAME}" ./charts/kube-agents') :]
        install = install[: install.index("HELM_EXIT=")]
        self.assertIn('--description "${HELM_RELEASE_DESCRIPTION}"', install)
        self.assertIn('HELM_RELEASE_DESCRIPTION="${CHART_DIGEST_DESCRIPTION_PREFIX}$(chart_digest ./charts/kube-agents)"', text)

    def test_the_digest_is_stable_and_follows_every_file(self):
        fn = re.search(r"^chart_digest\(\) \{.*?^\}$", CI_ENV.read_text(encoding="utf-8"), re.DOTALL | re.MULTILINE).group(0)
        with tempfile.TemporaryDirectory() as tmp:
            chart = pathlib.Path(tmp) / "chart"
            (chart / "templates").mkdir(parents=True)
            (chart / "Chart.yaml").write_text("name: c\n")
            (chart / "templates" / "a.yaml").write_text("a: 1\n")

            def digest(path: pathlib.Path) -> str:
                proc = run_bash(f"{fn}\nchart_digest {path}")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return proc.stdout.strip()

            first = digest(chart)
            self.assertRegex(first, r"\A[0-9a-f]{64}\Z")
            self.assertEqual(digest(chart), first)
            copy = pathlib.Path(tmp) / "elsewhere"
            subprocess.run(["cp", "-r", str(chart), str(copy)], check=True)
            self.assertEqual(digest(copy), first, "the digest must not depend on where the chart sits")
            (chart / "templates" / "a.yaml").write_text("a: 2\n")
            self.assertNotEqual(digest(chart), first)
            (copy / "templates" / "b.yaml").write_text("")
            self.assertNotEqual(digest(copy), first)


class HelmConfinementTest(unittest.TestCase):
    """The runner's whole use of helm against the release: one upgrade with one
    --set and its output discarded, and `helm history` reads. Nothing that prints
    values or rendered objects (`helm get`, `helm template`, --dry-run, --debug),
    and no --atomic."""

    FORBIDDEN = ("--dry-run", "--debug", "--atomic", "template", "get", "show", "status", "install", "rollback")

    def test_the_eval_runner_invokes_helm_nowhere_itself(self):
        calls = [l for l in code_lines(SCRIPT) if re.search(r"(^|[\s;&|(`$])helm\s", l)]
        self.assertEqual(calls, [])

    def helm_argvs(self, source: str) -> list[list[str]]:
        """Every list literal in the helper whose first element is "helm", as strings."""
        argvs = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.List) and node.elts and isinstance(node.elts[0], ast.Constant) and node.elts[0].value == "helm":
                argvs.append([e.value if isinstance(e, ast.Constant) else "<expr>" for e in node.elts])
        return argvs

    def check(self, source: str) -> None:
        argvs = self.helm_argvs(source)
        upgrades = [a for a in argvs if "upgrade" in a]
        self.assertEqual(len(upgrades), 1, argvs)
        upgrade = upgrades[0]
        self.assertEqual(upgrade[:2], ["helm", "upgrade"])
        self.assertEqual(upgrade.count("--set"), 1)
        self.assertFalse([a for a in upgrade if isinstance(a, str) and a.startswith("--set") and a != "--set"])
        self.assertIn("--reuse-values", upgrade)
        self.assertIn("--wait", upgrade)
        for argv in argvs:
            for word in self.FORBIDDEN:
                self.assertNotIn(word, argv, argv)
        # The read runner's verbs, from every self.helm(...) call: history only.
        verbs = re.findall(r"self\.helm\(\s*\"([a-z-]+)\"", source)
        self.assertTrue(verbs)
        self.assertEqual(set(verbs), {"history"})
        # The upgrade discards helm's output.
        self.assertIn("stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL", source)

    def test_the_helper_makes_one_upgrade_with_one_set_and_only_history_reads(self):
        self.check(HELPER.read_text(encoding="utf-8"))

    def test_the_check_catches_a_second_set(self):
        source = HELPER.read_text(encoding="utf-8").replace('"--reuse-values", "--set",', '"--reuse-values", "--set", "x=1", "--set",', 1)
        with self.assertRaises(AssertionError):
            self.check(source)

    def test_the_check_catches_a_second_helm_command(self):
        source = HELPER.read_text(encoding="utf-8") + '\nEXTRA = ["helm", "get", "values", "kube-agents"]\n'
        with self.assertRaises(AssertionError):
            self.check(source)

    def test_the_check_catches_a_values_read(self):
        source = HELPER.read_text(encoding="utf-8").replace('self.helm("history"', 'self.helm("get"', 1)
        with self.assertRaises(AssertionError):
            self.check(source)

    def test_the_check_catches_output_reaching_the_log(self):
        source = HELPER.read_text(encoding="utf-8").replace("stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL", "capture_output=True", 1)
        with self.assertRaises(AssertionError):
            self.check(source)


class CasesByPathTest(unittest.TestCase):
    def test_the_reader_runs_by_path_in_isolated_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = pathlib.Path(tmp) / "switch-case" / "task.yaml"
            task.parent.mkdir()
            task.write_text("id: switch-case\nwatcher_submit: true\n")
            result = subprocess.run(
                [sys.executable, "-I", str(HELPER), "cases", str(task)], cwd=tmp, capture_output=True, text=True, check=False
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "switch-case\n")


if __name__ == "__main__":
    unittest.main()
