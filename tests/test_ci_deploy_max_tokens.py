"""hack/ci-deploy.sh takes the output budget a run asks for and gives it to the chart.

The model rotation's job reads `max_tokens=<n>` from a `rotation.endpoints` line and passes
it to the script as `EVAL_MAX_TOKENS` (gke-labs/kube-agents#3332). The script refuses
anything but a positive integer of at most seven digits (the job's own 1 to 9999999) before
the lease is spent, and passes the value as `litellm.maxTokens`, the chart value that renders
`max_tokens` under every model alias. Unset or empty leaves the chart's default (none). The
functional cases run the block cut out between its marker comments.
"""

import pathlib
import shutil
import subprocess
import tempfile
import unittest

import yaml

from tests.testing.common import get_isolated_test_env

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"
_CHART = _REPO_ROOT / "charts" / "kube-agents"

_BEGIN_MARKER = "# --- max tokens: begin"
_END_MARKER = "# --- max tokens: end"
_HELM_LINE = '${MAX_TOKENS_HELM_ARGS[@]+"${MAX_TOKENS_HELM_ARGS[@]}"}'
_EFFORT_HELM_LINE = '--set-string "litellm.reasoningEffort=${EVAL_REASONING_EFFORT:-}"'
# The CI health digest quotes a FATAL line cut at this many characters.
_FATAL_LINE_MAX_CHARS = 200
_ARGS_PREFIX = "ARGS="

_HARNESS = """set -euo pipefail
eval "$(grep '^readonly EVAL_MAX_TOKENS_' "$CI_DEPLOY")"
eval "$(sed -n '/^{begin}/,/^{end}/p' "$CI_DEPLOY")"
printf '{prefix}[%s]\\n' "${{MAX_TOKENS_HELM_ARGS[*]+${{MAX_TOKENS_HELM_ARGS[*]}}}}"
"""


class CiDeployMaxTokensTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _CI_DEPLOY.read_text()

    def _run(self, max_tokens: str | None) -> subprocess.CompletedProcess:
        harness = _HARNESS.format(begin=_BEGIN_MARKER, end=_END_MARKER, prefix=_ARGS_PREFIX)
        overrides = {"CI_DEPLOY": str(_CI_DEPLOY)}
        absent: tuple[str, ...] = ()
        if max_tokens is None:
            absent = ("EVAL_MAX_TOKENS",)
        else:
            overrides["EVAL_MAX_TOKENS"] = max_tokens
        env = get_isolated_test_env(overrides=overrides, absent=absent)
        return subprocess.run(["bash", "-c", harness], capture_output=True, text=True, env=env)

    def test_the_block_sits_between_its_markers_once(self) -> None:
        self.assertEqual(self.text.count(_BEGIN_MARKER), 1)
        self.assertEqual(self.text.count(_END_MARKER), 1)
        self.assertLess(self.text.index(_BEGIN_MARKER), self.text.index(_END_MARKER))

    def test_the_script_names_the_variable_the_rotation_job_checks_for(self) -> None:
        self.assertIn("EVAL_MAX_TOKENS", self.text)

    def test_the_bound_is_declared_before_the_block(self) -> None:
        self.assertLess(self.text.index("readonly EVAL_MAX_TOKENS_FORM="), self.text.index(_BEGIN_MARKER))

    def test_the_helm_release_passes_the_budget_beside_the_effort(self) -> None:
        self.assertEqual(self.text.count(_HELM_LINE), 1, "hack/ci-deploy.sh must hand MAX_TOKENS_HELM_ARGS to the helm release")
        self.assertLess(self.text.index(_EFFORT_HELM_LINE), self.text.index(_HELM_LINE))

    def test_unset_and_empty_leave_the_chart_default(self) -> None:
        for max_tokens in (None, ""):
            with self.subTest(max_tokens=max_tokens):
                proc = self._run(max_tokens)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"{_ARGS_PREFIX}[]", proc.stdout)

    def test_a_positive_integer_sets_litellm_max_tokens(self) -> None:
        for max_tokens in ("1", "4096", "9999999"):
            with self.subTest(max_tokens=max_tokens):
                proc = self._run(max_tokens)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"{_ARGS_PREFIX}[--set litellm.maxTokens={max_tokens}]", proc.stdout)
                self.assertIn(f"output budget: {max_tokens}", proc.stdout)

    def test_any_other_value_stops_before_the_deploy_with_a_short_fatal_line(self) -> None:
        for max_tokens in ("0", "00", "0123", "-1", "10000000", "4k", "1e3", " 4096", "4096 ", "4096\n", "*", "1,2"):
            with self.subTest(max_tokens=max_tokens):
                proc = self._run(max_tokens)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertNotIn(_ARGS_PREFIX, proc.stdout)
                fatal = [line for line in proc.stderr.splitlines() if line.startswith("FATAL:")]
                self.assertEqual(len(fatal), 1, proc.stderr)
                self.assertLessEqual(len(fatal[0]), _FATAL_LINE_MAX_CHARS)
                self.assertIn("EVAL_MAX_TOKENS", fatal[0])

    @unittest.skipUnless(shutil.which("helm"), "helm is not installed")
    def test_the_chart_renders_the_budget_under_every_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rendered = subprocess.run(
                [
                    "helm", "template", "kube-agents", str(_CHART),
                    "--namespace", "kubeagents-system",
                    "--set", "platformAgent.harness.projectId=my-proj",
                    "--set", "platformAgent.harness.clusterName=my-cluster",
                    "--set", "platformAgent.harness.location=us-central1",
                    "--set", "operator.enabled=false",
                    "--set", "litellm.maxTokens=4096",
                    "--show-only", "templates/litellm.yaml",
                ],
                capture_output=True, text=True, cwd=tmp,
            )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        configmaps = [
            doc for doc in yaml.safe_load_all(rendered.stdout)
            if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "litellm-config"
        ]
        self.assertEqual(len(configmaps), 1, rendered.stdout[:500])
        config = yaml.safe_load(configmaps[0]["data"]["config.yaml"])
        aliases = config["model_list"]
        self.assertTrue(aliases)
        for entry in aliases:
            self.assertEqual(entry["litellm_params"].get("max_tokens"), 4096, entry)


if __name__ == "__main__":
    unittest.main()
