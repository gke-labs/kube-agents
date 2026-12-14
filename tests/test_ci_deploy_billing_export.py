"""The eval install's billing export setting: hack/ci-deploy.sh's 2a-ii block.

The fleet stack plants the billing export fixture and binds the queries' job
role on the platform service account in one apply (bench/tf/fleet/billing-export.tf).
The reconcile reaches the pool projects one at a time, so the deploy sets
billingExport only on a project whose IAM policy already shows that binding:
set anywhere else, every billing query would be refused. The block is run here
against a fake gcloud, and the values it hands Helm are rendered through the
chart, so the names it restates and the schema it has to satisfy are pinned
without a project.

Run: python3 -m unittest discover -s tests -p 'test_ci_deploy_billing_export.py' -v
"""

import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"
_FLEET_STACK = _REPO_ROOT / "bench" / "tf" / "fleet" / "billing-export.tf"
_CHART = _REPO_ROOT / "charts" / "kube-agents"
_PROJECT = "kube-agents-evals-3"
_ROLE = f"projects/{_PROJECT}/roles/kubeAgentsBillingExportJobs"
_MEMBER = f"serviceAccount:kubeagents-platform-gsa@{_PROJECT}.iam.gserviceaccount.com"
_PREFIX = "platformAgent.integration.billingExport."
# What the chart refuses to render without.
_CHART_REQUIRED_FLAGS = [
    "--set-string",
    "platformAgent.harness.clusterName=c",
    "--set-string",
    "platformAgent.harness.location=us-central1",
    "--set-string",
    f"platformAgent.harness.projectId={_PROJECT}",
]


def _deploy_constants() -> str:
    return "\n".join(line for line in _DEPLOY.read_text().splitlines() if line.startswith("readonly BILLING_EXPORT_"))


def _block() -> str:
    text = _DEPLOY.read_text()
    start = text.index("# ─── 2a-ii. The billing export fixture")
    end = text.index("\n# ─── ", start + 1)
    return text[start:end]


def _run_block(answer: str, exit_code: int = 0) -> tuple[subprocess.CompletedProcess, str]:
    """Runs the block with a fake gcloud whose policy read prints `answer`; returns the run and gcloud's argv."""
    with tempfile.TemporaryDirectory() as tmp:
        bin_dir = pathlib.Path(tmp)
        log = bin_dir / "calls.log"
        gcloud = bin_dir / "gcloud"
        gcloud.write_text(
            textwrap.dedent(f"""\
                #!/usr/bin/env bash
                printf '%s\\n' "$*" >>"{log}"
                printf '%s' "{answer}"
                exit {exit_code}
                """)
        )
        gcloud.chmod(0o755)
        script = (
            "set -euo pipefail\n"
            + _deploy_constants()
            + f'\nPROJECT_ID="{_PROJECT}"\nGSA_NAME="kubeagents-platform-gsa"\n'
            + _block()
            + '\nprintf "ARG %s\\n" ${BILLING_EXPORT_HELM_ARGS[@]+"${BILLING_EXPORT_HELM_ARGS[@]}"}\n'
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
            check=False,
        )
        return proc, log.read_text() if log.exists() else ""


def _args(proc: subprocess.CompletedProcess) -> list[str]:
    """The values handed to Helm, without the --set-string that precedes each."""
    printed = [line[len("ARG ") :] for line in proc.stdout.splitlines() if line.startswith("ARG ")]
    return [value for value in printed if value and value != "--set-string"]


class DeployBlockTest(unittest.TestCase):
    def test_a_project_with_the_binding_gets_the_fixture_as_its_billing_export(self):
        proc, calls = _run_block(_ROLE)
        self.assertEqual(0, proc.returncode, proc.stderr)
        values = dict(a[len(_PREFIX) :].split("=", 1) for a in _args(proc) if a.startswith(_PREFIX))
        self.assertEqual(
            {
                "jobProject": _PROJECT,
                "location": "US",
                "standardTable.table": f"{_PROJECT}.billing_export_fixture.gcp_billing_export_v1_fixture",
                "standardTable.viewSources[0]": f"{_PROJECT}.billing_export_fixture_rows.rows",
                "standardTable.partitionColumn": "partition_time",
                "maxBytesBilledPerQuery": "1Gi",
                "maxBytesBilledPerDay": "50Gi",
            },
            values,
        )
        # One read of the leased project's policy, filtered to the one binding.
        self.assertEqual(1, len(calls.splitlines()), calls)
        self.assertIn(f"projects get-iam-policy {_PROJECT} ", calls)
        self.assertIn(f"bindings.role={_ROLE} AND bindings.members={_MEMBER}", calls)

    def test_a_project_the_reconcile_has_not_reached_is_installed_without_it(self):
        proc, _ = _run_block("")
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], _args(proc))
        self.assertIn("installing without billingExport", proc.stdout)
        self.assertIn("is not bound", proc.stdout)

    def test_another_role_in_the_answer_is_not_the_binding(self):
        proc, _ = _run_block("projects/kube-agents-evals-4/roles/kubeAgentsBillingExportJobs")
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], _args(proc))

    def test_a_policy_read_that_fails_leaves_it_off_and_the_deploy_goes_on(self):
        proc, _ = _run_block(_ROLE, exit_code=1)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual([], _args(proc))
        self.assertIn("could not read", proc.stdout)

    def test_the_block_changes_nothing_in_the_project(self):
        block = _block()
        gcloud_calls = re.findall(r"gcloud ([a-z-]+(?: [a-z-]+)*)", block)
        self.assertEqual(["projects get-iam-policy"], gcloud_calls)

    def test_the_helm_install_carries_the_args(self):
        self.assertIn('${BILLING_EXPORT_HELM_ARGS[@]+"${BILLING_EXPORT_HELM_ARGS[@]}"}', _DEPLOY.read_text())


class FixtureNamesTest(unittest.TestCase):
    """The deploy restates the fleet stack's names; a rename in one alone points the install at nothing."""

    def _local(self, name: str) -> str:
        return re.search(rf'^\s*{name}\s*=\s*"([^"]+)"$', _FLEET_STACK.read_text(), re.MULTILINE).group(1)

    def _constant(self, name: str) -> str:
        return re.search(rf'^readonly {name}="([^"]+)"$', _DEPLOY.read_text(), re.MULTILINE).group(1)

    def test_the_view_the_rows_and_the_location_are_the_stacks(self):
        self.assertEqual(
            f"{self._local('billing_export_view_dataset')}.{self._local('billing_export_view')}",
            self._constant("BILLING_EXPORT_FIXTURE_VIEW"),
        )
        self.assertEqual(
            f"{self._local('billing_export_rows_dataset')}.{self._local('billing_export_rows_table')}",
            self._constant("BILLING_EXPORT_FIXTURE_ROWS"),
        )
        self.assertEqual(self._local("billing_export_location"), self._constant("BILLING_EXPORT_FIXTURE_LOCATION"))

    def test_the_job_role_is_the_one_the_stack_binds(self):
        self.assertIn(f'"{self._constant("BILLING_EXPORT_JOBS_ROLE_ID")}"', _FLEET_STACK.read_text())

    def test_the_partition_column_is_one_the_view_selects(self):
        self.assertIn(f" AS {self._constant('BILLING_EXPORT_FIXTURE_PARTITION_COLUMN')}", _FLEET_STACK.read_text())


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class ChartRenderTest(unittest.TestCase):
    def test_the_chart_takes_the_values_and_writes_them_on_the_resource(self):
        proc, _ = _run_block(_ROLE)
        flags = [flag for a in _args(proc) for flag in ("--set-string", a)]
        done = subprocess.run(
            ["helm", "template", "kube-agents", str(_CHART), *_CHART_REQUIRED_FLAGS, *flags],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        self.assertIn("billingExport:", done.stdout)
        self.assertIn(f"table: {_PROJECT}.billing_export_fixture.gcp_billing_export_v1_fixture", done.stdout)
        self.assertIn(f"- {_PROJECT}.billing_export_fixture_rows.rows", done.stdout)


if __name__ == "__main__":
    unittest.main()
