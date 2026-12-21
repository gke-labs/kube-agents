"""Tests for the .evals/ eval-runner discovery manifest and kind scripts."""

from pathlib import Path
import os
import subprocess
import sys
import unittest

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EVALS_DIR = REPO_ROOT / ".evals"
EVALS_LIST = EVALS_DIR / "list"
SETUP_KIND = EVALS_DIR / "setup-kind.sh"
RUN_KIND_CASE = EVALS_DIR / "run-kind-case.sh"
EXPECTED_SCRIPTS = (
    "list",
    "build-images.sh",
    "setup-kind.sh",
    "run-kind-case.sh",
    "reset-kind.sh",
)
SEEDED_CLUSTER_TASKS = (
    "chat-reply-under-kept-report-after-roll",
    "cluster-agent-kcc-audit-collector",
    "cluster-agent-security-audit-script",
    "cluster-agent-storage-audit-collector",
)


class EvalsKindTest(unittest.TestCase):
    def test_list_emits_valid_kind_manifest(self):
        proc = subprocess.run(
            [sys.executable, str(EVALS_LIST)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = yaml.safe_load(proc.stdout)

        prebuild = manifest["prebuilds"]["kube-agents-images"]
        self.assertIn(".evals/build-images.sh", prebuild["paths"])

        eval_sets = {es["name"]: es for es in manifest["evalSets"]}
        self.assertEqual(
            set(eval_sets),
            {
                "kind-kube-agents",
                "kind-kube-agents-session",
                "kind-kube-agents-cap2",
                "kind-kube-agents-api",
                "kind-kube-agents-gitea",
            },
        )
        self.assertGreater(len(eval_sets["kind-kube-agents"]["evals"]), 0)
        self.assertGreater(len(eval_sets["kind-kube-agents-session"]["evals"]), 0)
        self.assertEqual(
            eval_sets["kind-kube-agents-gitea"]["setupCommand"],
            ["env", "EVAL_FORGE=gitea", "bash", ".evals/setup-kind.sh"],
        )
        self.assertIn(
            "kube-agents/gitops-pdb-pr-gitea",
            {entry["id"] for entry in eval_sets["kind-kube-agents-gitea"]["evals"]},
        )

        seen_ids = set()
        for eval_set in eval_sets.values():
            for entry in eval_set["evals"]:
                eval_id = entry["id"]
                self.assertNotIn(eval_id, seen_ids, f"duplicate eval id {eval_id}")
                seen_ids.add(eval_id)
                spec_path = REPO_ROOT / entry["spec"]
                self.assertTrue(spec_path.is_file(), f"missing spec {entry['spec']}")
                task = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
                self.assertEqual((task.get("infrastructure") or {}).get("deployer"), "noop")
                self.assertFalse(task.get("fixtures"), f"{eval_id} declares fixtures")

        for task_id in SEEDED_CLUSTER_TASKS:
            self.assertNotIn(f"kube-agents/{task_id}", seen_ids)

    def test_scripts_executable_and_plumbing(self):
        for name in EXPECTED_SCRIPTS:
            path = EVALS_DIR / name
            self.assertTrue(path.is_file(), f"missing {path}")
            self.assertTrue(os.access(path, os.X_OK), f"{path} is not executable")

        setup_text = SETUP_KIND.read_text(encoding="utf-8")
        run_text = RUN_KIND_CASE.read_text(encoding="utf-8")
        self.assertIn('CLUSTER="kube-agents-eval"', setup_text)
        self.assertIn('CLUSTER="kube-agents-eval"', run_text)
        self.assertIn('CLUSTER_NAME="${CLUSTER}"', run_text)
        self.assertNotIn('CLUSTER_NAME="kind"', run_text)
        self.assertIn("existing_key()", setup_text)

        sandbox_df = (REPO_ROOT / "deploy/sandbox/Dockerfile").read_text(encoding="utf-8")
        platform_df = (REPO_ROOT / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
        for arg in ("KUBECTL_VERSION", "KUBECTL_SHA256_AMD64", "KUBECTL_SHA256_ARM64", "HELM_VERSION"):
            self.assertIn(f"ARG {arg}=", sandbox_df)
        for arg in ("UV_VERSION", "UV_SHA256_AMD64", "UV_SHA256_ARM64"):
            self.assertIn(f"ARG {arg}=", platform_df)


if __name__ == "__main__":
    unittest.main()
