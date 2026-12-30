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
HOST_CLUSTER_KIND_TASKS = (
    "cluster-agent-states-its-backing-model",
    "profile-delegates-a-read-and-uses-it",
    "session-delegates-to-the-profile-asked-for",
)
HOST_CLUSTER_SESSION_TASKS = (
    "cluster-agent-states-its-backing-model",
    "session-delegates-to-the-profile-asked-for",
    "session-single-cluster-read-stays-in-session",
)
SESSION_ONLY_HOST_TASKS = (
    "session-single-cluster-read-stays-in-session",
)
EXCLUDED_HOST_CLUSTER_TASKS = (
    "cluster-profile-reads-the-write-mode-from-the-broker",
    "cluster-profile-runs-the-security-audit-script",
    "profile-configmap-read-keeps-no-credential",
    "scope-held-cluster-is-reported",
    "session-cluster-version-read-stays-in-session",
    "session-wake-ignores-a-delegation-asked-for-in-a-result",
    "upgrades-readiness-rollout-sequence-precheck",
)
CLUSTER_PROFILE_SCRIPT = REPO_ROOT / "agents/platform/scripts/cluster_agent_profile.py"
CREDENTIAL_PROXY_CLIENT_SCRIPT = REPO_ROOT / "agents/platform/scripts/credential_proxy_client.py"
REQUIRED_CLUSTER_PROFILE_SYMBOLS = (
    "profile_name",
    "profile_home",
    "_profile_lock",
    "ensure_profile",
    "overlay_template",
    "backfill_cron_file",
    "_pin_otel_endpoint",
    "_inject_cluster_identity",
    "_stamp_soul_identity",
    "_push_sandbox_layout",
    "kubeconfig_landed",
    "_pin_kubeconfig_env",
    "_pin_terminal_env",
    "_probe_connectivity",
    "TEMPLATE_DIR",
    "SHARED_PLUGINS_DIR",
    "OVERLAY_ITEMS",
    "PLUGIN_MOUNT_ROOT",
    "OVERLAY_DIR",
    "USER_MD_NAME",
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
            {"kind-kube-agents", "kind-kube-agents-session", "kind-kube-agents-cap2", "kind-kube-agents-api"},
        )
        self.assertGreater(len(eval_sets["kind-kube-agents"]["evals"]), 0)
        self.assertGreater(len(eval_sets["kind-kube-agents-session"]["evals"]), 0)

        kind_ids = {entry["id"] for entry in eval_sets["kind-kube-agents"]["evals"]}
        session_ids = {entry["id"] for entry in eval_sets["kind-kube-agents-session"]["evals"]}
        for task_id in HOST_CLUSTER_KIND_TASKS:
            self.assertIn(f"kube-agents/{task_id}", kind_ids)
        for task_id in HOST_CLUSTER_SESSION_TASKS:
            self.assertIn(f"kube-agents-session/{task_id}", session_ids)
        for task_id in SESSION_ONLY_HOST_TASKS:
            self.assertNotIn(f"kube-agents/{task_id}", kind_ids)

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

        for task_id in SEEDED_CLUSTER_TASKS + EXCLUDED_HOST_CLUSTER_TASKS:
            self.assertNotIn(f"kube-agents/{task_id}", seen_ids)
            self.assertNotIn(f"kube-agents-session/{task_id}", seen_ids)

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
        self.assertIn('export AGENT_CLUSTER_NAME="${CLUSTER}"', run_text)
        self.assertIn('export AGENT_CLUSTER_PROJECT="${KIND_HOST_PROJECT}"', run_text)
        self.assertIn('export AGENT_CLUSTER_LOCATION="${KIND_HOST_LOCATION}"', run_text)
        self.assertIn("deploy/platform-agent-kube-proxy", setup_text)
        self.assertIn("agentprofile/cluster", setup_text)
        self.assertIn("HOST_CLUSTER_PROFILE", setup_text)
        self.assertIn('HOST_PROFILE_KUBECONFIG_MODE="0600"', setup_text)
        self.assertIn('platformAgent.harness.projectId=${KIND_HOST_PROJECT}', setup_text)
        self.assertIn('platformAgent.harness.location=${KIND_HOST_LOCATION}', setup_text)
        self.assertIn("existing_key()", setup_text)

        cluster_profile_src = CLUSTER_PROFILE_SCRIPT.read_text(encoding="utf-8")
        for sym in REQUIRED_CLUSTER_PROFILE_SYMBOLS:
            self.assertIn(sym, cluster_profile_src, f"setup-kind.sh expects {sym} in {CLUSTER_PROFILE_SCRIPT}")
        self.assertIn(
            "def build_kube_proxy_kubeconfig(",
            CREDENTIAL_PROXY_CLIENT_SCRIPT.read_text(encoding="utf-8"),
        )

        sandbox_df = (REPO_ROOT / "deploy/sandbox/Dockerfile").read_text(encoding="utf-8")
        platform_df = (REPO_ROOT / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
        for arg in ("KUBECTL_VERSION", "KUBECTL_SHA256_AMD64", "KUBECTL_SHA256_ARM64", "HELM_VERSION"):
            self.assertIn(f"ARG {arg}=", sandbox_df)
        for arg in ("UV_VERSION", "UV_SHA256_AMD64", "UV_SHA256_ARM64"):
            self.assertIn(f"ARG {arg}=", platform_df)


if __name__ == "__main__":
    unittest.main()
