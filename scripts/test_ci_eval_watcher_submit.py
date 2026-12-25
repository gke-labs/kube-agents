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


class LoopTest(unittest.TestCase):
    text = SCRIPT.read_text(encoding="utf-8")

    def block(self, start: str, end: str) -> str:
        i = self.text.index(start)
        return self.text[i : self.text.index(end, i)]

    def test_a_switching_case_is_skipped_by_the_hold_loop(self):
        loop = self.block("for SCOPE_LINE in ${SCOPE_HOLD_LINES[@]", "\n# Phase 3, before phase 4")
        body = "\n".join(
            [
                "CLUSTER_TOTAL=0 EVAL_REPETITIONS=1 EVAL_UNIT_LAUNCH_STAGGER_SECONDS=0",
                "SCOPE_HOLD_LINES=('held {}' 'both {}')",
                "WATCHER_SUBMIT_NAMES=both",
                "WATCHER_SUBMIT_LINES=(both)",
                "TASK_NAMES=(held both)",
                "TASKS=(t u)",
                'scope_hold_apply() { echo "APPLY $1"; }',
                "launch_units() { :; }",
                "scope_hold_restore() { :; }",
                loop,
            ]
        )
        proc = run_bash(body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([l for l in proc.stdout.splitlines() if l.startswith("APPLY")], ["APPLY held"])

    def test_phase_4_launches_and_counts_each_case_s_own_repetitions(self):
        loop = self.block("for WATCHER_CASE in ${WATCHER_SUBMIT_LINES[@]", "\nstop_chain_audits_watch\n")
        count = self.block("WATCHER_TOTAL=0\n", "\n\n")
        body = "\n".join(
            [
                "EVAL_REPETITIONS=3 EVAL_UNIT_LAUNCH_STAGGER_SECONDS=0 GATEWAY_LOG_TAIL_LINES=1 GATEWAY_LOG_MAX_BYTES=1",
                "AGENT_CLUSTER_CONTEXT=c TARGET_NAMESPACE=n AGENT_SERVICE_NAME=a ARTIFACT_DIR=.",
                "WATCHER_SUBMIT_LINES=(sw)",
                "TASK_NAMES=(sw)",
                "TASKS=(t)",
                "case_repetitions() { echo 2; }",
                "watcher_submit_apply() { return 0; }",
                'launch_units() { printf "%s\\n" "$1" | grep -c . | sed "s/^/LAUNCHED /"; }',
                "watcher_submit_restore() { :; }",
                "kubectl() { :; }",
                "last_bytes() { :; }",
                count,
                'echo "TOTAL ${WATCHER_TOTAL}"',
                loop,
            ]
        )
        proc = run_bash(body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("TOTAL 2", proc.stdout)
        self.assertIn("LAUNCHED 2", proc.stdout)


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
        self.assertIn('HELM_CHART_DIGEST="$(chart_digest ./charts/kube-agents)" || HELM_CHART_DIGEST="unavailable"', text)
        self.assertIn('HELM_RELEASE_DESCRIPTION="${CHART_DIGEST_DESCRIPTION_PREFIX}${HELM_CHART_DIGEST}"', text)

    def digest_fn(self) -> str:
        return re.search(r"^chart_digest\(\) \{.*?^\}$", CI_ENV.read_text(encoding="utf-8"), re.DOTALL | re.MULTILINE).group(0)

    def digest(self, path: pathlib.Path) -> subprocess.CompletedProcess:
        return run_bash(f"{self.digest_fn()}\nchart_digest {path}")

    def git(self, cwd: pathlib.Path, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=cwd, check=True, capture_output=True,
        )  # fmt: skip

    def checkout(self, root: pathlib.Path) -> pathlib.Path:
        """A git repository holding a small chart under charts/c, committed."""
        chart = root / "charts" / "c"
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text("name: c\nversion: 0.1.0\n")
        (chart / "values.yaml").write_text("key: default\n")
        (chart / "templates" / "a.yaml").write_text("a: {{ .Values.key }}\n")
        self.git(root, "init", "-q")
        self.git(root, "add", "-A")
        self.git(root, "commit", "-q", "-m", "c")
        return chart

    def test_two_identical_checkouts_stamp_the_same_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            one = self.checkout(pathlib.Path(tmp) / "one")
            two_root = pathlib.Path(tmp) / "two"
            subprocess.run(["git", "clone", "-q", str(one.parent.parent), str(two_root)], check=True, capture_output=True)
            first, again, other = self.digest(one), self.digest(one), self.digest(two_root / "charts" / "c")
            for proc in (first, again, other):
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertRegex(first.stdout.strip(), r"\A[0-9a-f]{64}\Z")
            self.assertEqual(again.stdout, first.stdout)
            self.assertEqual(other.stdout, first.stdout)

    def test_a_changed_tracked_file_changes_the_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            chart = self.checkout(pathlib.Path(tmp))
            first = self.digest(chart).stdout
            (chart / "templates" / "a.yaml").write_text("a: changed\n")
            self.assertNotEqual(self.digest(chart).stdout, first)

    def test_values_outside_the_tracked_chart_never_reach_the_digest(self):
        # What the deploy passes (--set, --set-file, an override file beside the
        # chart) holds credentials, and a hash of a low-entropy secret leaks it.
        with tempfile.TemporaryDirectory() as tmp:
            chart = self.checkout(pathlib.Path(tmp))
            first = self.digest(chart).stdout
            (chart / "override-values.yaml").write_text("platformAgent:\n  credentials:\n    data:\n      API_SERVER_KEY: hunter2\n")
            (chart / "templates" / "secret-values.yaml").write_text("k: v\n")
            proc = run_bash(f"{self.digest_fn()}\nAPI_SERVER_KEY=hunter2 chart_digest {chart}")
            self.assertEqual(proc.stdout, first)
            self.assertEqual(self.digest(chart).stdout, first)

    def test_no_digest_outside_a_git_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            chart = pathlib.Path(tmp) / "c"
            chart.mkdir()
            (chart / "Chart.yaml").write_text("name: c\n")
            proc = self.digest(chart)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")

    def test_the_deploy_stamps_unavailable_rather_than_failing(self):
        text = DEPLOY.read_text(encoding="utf-8")
        line = next(l for l in text.splitlines() if l.startswith("HELM_CHART_DIGEST="))
        proc = run_bash(f"set -e\nchart_digest() {{ return 1; }}\nCHART_DIGEST_DESCRIPTION_PREFIX=chart-digest=\n{line}\necho \"$HELM_CHART_DIGEST\"")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "unavailable")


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
        tree = ast.parse(source)
        # The read runner's verbs, from every self.helm(...) call: history only.
        verbs = [
            node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else "<expr>"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "helm"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
        ]
        self.assertTrue(verbs)
        self.assertEqual(set(verbs), {"history"})
        # The upgrade discards helm's output: the subprocess.run in
        # helm_upgrade_runner passes stdout and stderr as DEVNULL and captures nothing.
        runner = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "helm_upgrade_runner")
        runs = [
            n for n in ast.walk(runner)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "run"
        ]  # fmt: skip
        self.assertEqual(len(runs), 1)
        keywords = {k.arg: ast.unparse(k.value) for k in runs[0].keywords}
        self.assertEqual(keywords.get("stdout"), "subprocess.DEVNULL")
        self.assertEqual(keywords.get("stderr"), "subprocess.DEVNULL")
        self.assertNotIn("capture_output", keywords)

    def mutated(self, pattern: str, replacement: str) -> str:
        source = HELPER.read_text(encoding="utf-8")
        changed, count = re.subn(pattern, replacement, source, count=1, flags=re.DOTALL)
        self.assertEqual(count, 1, f"the mutation {pattern!r} matched nothing; the test would prove nothing")
        return changed

    def test_the_helper_makes_one_upgrade_with_one_set_and_only_history_reads(self):
        self.check(HELPER.read_text(encoding="utf-8"))

    def test_the_check_catches_a_second_set(self):
        with self.assertRaises(AssertionError):
            self.check(self.mutated(r'"--reuse-values",\s*"--set",', '"--reuse-values", "--set", "x=1", "--set",'))

    def test_the_check_catches_a_second_helm_command(self):
        source = HELPER.read_text(encoding="utf-8") + '\nEXTRA = ["helm", "get", "values", "kube-agents"]\n'
        with self.assertRaises(AssertionError):
            self.check(source)

    def test_the_check_catches_a_values_read(self):
        with self.assertRaises(AssertionError):
            self.check(self.mutated(r'self\.helm\(\s*"history"', 'self.helm("get"'))

    def test_the_check_catches_output_reaching_the_log(self):
        with self.assertRaises(AssertionError):
            self.check(self.mutated(r"stdout=subprocess\.DEVNULL,\s*stderr=subprocess\.DEVNULL", "capture_output=True"))

    def test_the_check_catches_stderr_alone_reaching_the_log(self):
        with self.assertRaises(AssertionError):
            self.check(self.mutated(r"stderr=subprocess\.DEVNULL", "stderr=None"))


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
