"""Contract, pin, injection-safety, and smoke tests for .github/actions/verify-pr/action.yml."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
ACTION_FILE = REPO_ROOT / ".github" / "actions" / "verify-pr" / "action.yml"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

SHA_PIN_RE = re.compile(r"@[0-9a-f]{40}$")
VERSION_COMMENT_RE = re.compile(r"#\s*v?\d")
USES_LINE_RE = re.compile(r"""^\s*-?\s*uses:\s*(?P<quote>["']?)(?P<ref>[^\s"']+)(?P=quote)(?P<rest>.*)$""")
UNSAFE_RUN_INTERPOLATION_RE = re.compile(r"\$\{\{\s*(?:inputs|github\.event)\.")

EXPECTED_OUTPUTS = (
    "verdict",
    "risk-tier",
    "blocked-count",
    "warn-count",
    "report-path",
    "post-merge-marker",
)
EXPECTED_INPUTS = (
    "repo-root",
    "base-ref",
    "head-ref",
    "files",
    "fail-on",
    "max-risk",
    "post-merge-marker",
    "post-merge-mode",
    "write-summary",
    "report-path",
)


def _workflow_pins_by_action() -> dict[str, set[str]]:
    pins: dict[str, set[str]] = {}
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")) + sorted(WORKFLOWS_DIR.glob("*.yaml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = USES_LINE_RE.match(line)
            if not match:
                continue
            ref = match.group("ref")
            if ref.startswith("./") or ref.startswith("docker://") or "@" not in ref:
                continue
            action_name, _ = ref.split("@", 1)
            pins.setdefault(action_name, set()).add(ref)
    return pins


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class VerifyPRActionContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.raw_text = ACTION_FILE.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.raw_text)

    def test_composite_action_structure_inputs_and_outputs(self) -> None:
        self.assertIsInstance(self.doc, dict)
        self.assertEqual(self.doc["runs"]["using"], "composite")
        inputs = self.doc.get("inputs") or {}
        outputs = self.doc.get("outputs") or {}
        for name in EXPECTED_INPUTS:
            self.assertIn(name, inputs, f"missing expected input {name!r}")
        for name in EXPECTED_OUTPUTS:
            self.assertIn(name, outputs, f"missing expected output {name!r}")
            self.assertIn("steps.verify.outputs.", str(outputs[name].get("value") or ""))

    def test_every_third_party_uses_is_sha_pinned_and_matches_workflows(self) -> None:
        workflow_pins = _workflow_pins_by_action()
        steps = self.doc["runs"]["steps"]
        raw_uses: dict[str, list[str]] = {}
        for line in self.raw_text.splitlines():
            m = USES_LINE_RE.match(line)
            if m:
                raw_uses.setdefault(m.group("ref"), []).append(line)

        third_party_count = 0
        for step in steps:
            uses = step.get("uses")
            if not isinstance(uses, str) or uses.startswith("./"):
                continue
            third_party_count += 1
            self.assertRegex(uses, SHA_PIN_RE, f"action {uses!r} must be pinned to a 40-hex commit SHA")
            matching_lines = raw_uses.get(uses) or []
            self.assertTrue(matching_lines, f"could not find raw uses line for {uses!r}")
            for raw_line in matching_lines:
                self.assertRegex(
                    raw_line,
                    VERSION_COMMENT_RE,
                    f"action {uses!r} must carry a trailing version comment (# vX.Y.Z)",
                )
            action_name = uses.split("@", 1)[0]
            if action_name in workflow_pins:
                self.assertIn(
                    uses,
                    workflow_pins[action_name],
                    f"{uses!r} drifts from workflow pins {sorted(workflow_pins[action_name])}",
                )
            # Composite action must not trigger Actions cache restores without a caller timeout cap.
            if action_name.lower() == "actions/setup-python":
                self.assertFalse((step.get("with") or {}).get("cache"))

        self.assertGreaterEqual(third_party_count, 1)

    def test_run_steps_do_not_interpolate_untrusted_inputs_or_events(self) -> None:
        for step in self.doc["runs"]["steps"]:
            run_body = step.get("run")
            if not isinstance(run_body, str):
                continue
            self.assertIsNone(
                UNSAFE_RUN_INTERPOLATION_RE.search(run_body),
                f"step {step.get('name')!r} interpolates inputs/event payload directly into run:",
            )

    def test_bash_steps_pass_shellcheck_when_available(self) -> None:
        if shutil.which("shellcheck") is None:
            self.skipTest("shellcheck not installed")
        with tempfile.TemporaryDirectory() as tmp:
            for idx, step in enumerate(self.doc["runs"]["steps"]):
                run_body = step.get("run")
                if not isinstance(run_body, str):
                    continue
                script_path = Path(tmp) / f"step_{idx}.sh"
                script_path.write_text("#!/usr/bin/env bash\n" + run_body, encoding="utf-8")
                proc = subprocess.run(
                    ["shellcheck", "-S", "warning", str(script_path)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"shellcheck failed on step {step.get('name')!r}:\n{proc.stdout}{proc.stderr}",
                )

    def test_action_verify_step_runs_end_to_end_on_sample_gitops_repo(self) -> None:
        verify_step = next(s for s in self.doc["runs"]["steps"] if s.get("id") == "verify")
        run_script = verify_step["run"]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample-gitops"
            sample.mkdir()
            _git(sample, "init", "-b", "main")
            _git(sample, "config", "user.name", "Test User")
            _git(sample, "config", "user.email", "test@example.com")

            dec = sample / "knowledge" / "decision" / "DEC-2026-010.md"
            dec.parent.mkdir(parents=True, exist_ok=True)
            dec.write_text(
                "---\n"
                "type: decision\n"
                "id: DEC-2026-010\n"
                "title: Keep checkout replicas >= 2\n"
                "status: active\n"
                "date: 2026-10-01\n"
                "scope:\n"
                "  paths:\n"
                "    - clusters/**/checkout/**\n"
                "guard:\n"
                "  rule: checkout replicas must be >= 2.\n"
                "  severity: block\n"
                "  expect:\n"
                "    file: \"clusters/**/checkout/*.yaml\"\n"
                "    path: spec.replicas\n"
                "    op: \">=\"\n"
                "    value: 2\n"
                "---\n\nHigh availability requirement.\n",
                encoding="utf-8",
            )
            deploy = sample / "clusters" / "dev-east" / "checkout" / "deploy.yaml"
            deploy.parent.mkdir(parents=True, exist_ok=True)
            deploy.write_text(
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: checkout\n  namespace: checkout\n"
                "spec:\n  replicas: 3\n  selector:\n    matchLabels:\n      app: checkout\n"
                "  template:\n    metadata:\n      labels:\n        app: checkout\n"
                "    spec:\n      containers:\n      - name: checkout\n        image: us-docker.pkg.dev/example/apps/checkout:1.0.0\n",
                encoding="utf-8",
            )
            _git(sample, "add", ".")
            _git(sample, "commit", "-m", "chore: baseline")
            base_sha = _git(sample, "rev-parse", "HEAD")

            _git(sample, "checkout", "-b", "feat/bump")
            deploy.write_text(
                deploy.read_text(encoding="utf-8").replace("checkout:1.0.0", "checkout:1.0.1"),
                encoding="utf-8",
            )
            _git(sample, "add", ".")
            _git(sample, "commit", "-m", "chore: bump checkout patch image")

            gh_output = tmp_path / "github_output.txt"
            gh_summary = tmp_path / "github_summary.md"
            report_path = tmp_path / "report.json"

            env = {
                **os.environ,
                "ACTION_PATH": str(ACTION_FILE.parent),
                "INPUT_REPO_ROOT": str(sample),
                "INPUT_BASE_REF": base_sha,
                "INPUT_HEAD_REF": "HEAD",
                "INPUT_FILES": "",
                "INPUT_KNOWLEDGE_ROOT": "",
                "INPUT_FAIL_ON": "block",
                "INPUT_MAX_RISK": "",
                "INPUT_POST_MERGE_MARKER": "true",
                "INPUT_POST_MERGE_MODE": "report",
                "INPUT_WRITE_SUMMARY": "true",
                "INPUT_REPORT_PATH": str(report_path),
                "RUNNER_TEMP_DIR": str(tmp_path),
                "GITHUB_OUTPUT": str(gh_output),
                "GITHUB_STEP_SUMMARY": str(gh_summary),
            }
            proc = subprocess.run(
                ["bash", "-c", run_script],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(report_path.is_file())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["verdict"], "pass")
            self.assertEqual(report["risk"]["risk_level"], "low")

            out_text = gh_output.read_text(encoding="utf-8")
            self.assertIn("verdict=pass\n", out_text)
            self.assertIn("risk-tier=low\n", out_text)
            self.assertIn("blocked-count=0\n", out_text)
            self.assertIn("warn-count=0\n", out_text)
            self.assertIn(f"report-path={report_path}\n", out_text)
            self.assertIn("KUBEAGENTS_POST_MERGE_CHECK=report", out_text)

            summary_text = gh_summary.read_text(encoding="utf-8")
            self.assertIn("## kube-agents Pre-Merge Verification: PASS", summary_text)
            self.assertIn("DEC-2026-010", summary_text)
            self.assertIn("<!-- kube-agents:verify-pr", summary_text)
            self.assertNotIn("<!-- kube-agents:post-merge-check", summary_text)

            # Now violate DEC-2026-010 (replicas: 1) and ensure outputs + summary are STILL written before exit 1
            deploy.write_text(
                deploy.read_text(encoding="utf-8").replace("replicas: 3", "replicas: 1"),
                encoding="utf-8",
            )
            _git(sample, "add", ".")
            _git(sample, "commit", "-m", "chore: scale checkout to 1")

            gh_output_blk = tmp_path / "github_output_block.txt"
            gh_summary_blk = tmp_path / "github_summary_block.md"
            report_path_blk = tmp_path / "report_block.json"
            env_blk = {
                **env,
                "INPUT_REPORT_PATH": str(report_path_blk),
                "GITHUB_OUTPUT": str(gh_output_blk),
                "GITHUB_STEP_SUMMARY": str(gh_summary_blk),
            }
            proc_blk = subprocess.run(
                ["bash", "-c", run_script],
                env=env_blk,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_blk.returncode, 1, proc_blk.stdout + proc_blk.stderr)
            out_blk = gh_output_blk.read_text(encoding="utf-8")
            self.assertIn("verdict=block\n", out_blk)
            self.assertIn("blocked-count=1\n", out_blk)
            summary_blk = gh_summary_blk.read_text(encoding="utf-8")
            self.assertIn("## kube-agents Pre-Merge Verification: BLOCK", summary_blk)
            self.assertIn("DEC-2026-010", summary_blk)

    def test_action_fails_closed_on_unfetchable_base_ref_with_stale_fetch_head(self) -> None:
        verify_step = next(s for s in self.doc["runs"]["steps"] if s.get("id") == "verify")
        run_script = verify_step["run"]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample-gitops"
            sample.mkdir()
            _git(sample, "init", "-b", "main")
            _git(sample, "config", "user.name", "Test User")
            _git(sample, "config", "user.email", "test@example.com")
            deploy = sample / "clusters" / "dev-east" / "checkout" / "deploy.yaml"
            deploy.parent.mkdir(parents=True, exist_ok=True)
            deploy.write_text("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm\n", encoding="utf-8")
            _git(sample, "add", ".")
            _git(sample, "commit", "-m", "chore: baseline")
            head_sha = _git(sample, "rev-parse", "HEAD")

            # Plant a stale FETCH_HEAD pointing to HEAD so a broken fallback would produce a false empty-diff PASS.
            (sample / ".git" / "FETCH_HEAD").write_text(f"{head_sha}\t\tbranch 'main' of origin\n", encoding="utf-8")

            env = {
                **os.environ,
                "ACTION_PATH": str(ACTION_FILE.parent),
                "INPUT_REPO_ROOT": str(sample),
                "INPUT_BASE_REF": "nonexistent-base-ref-that-cannot-be-fetched",
                "INPUT_HEAD_REF": "HEAD",
                "INPUT_FILES": "",
                "INPUT_KNOWLEDGE_ROOT": "",
                "INPUT_FAIL_ON": "block",
                "INPUT_MAX_RISK": "",
                "INPUT_POST_MERGE_MARKER": "false",
                "INPUT_POST_MERGE_MODE": "report",
                "INPUT_WRITE_SUMMARY": "false",
                "INPUT_REPORT_PATH": str(tmp_path / "report.json"),
                "RUNNER_TEMP_DIR": str(tmp_path),
            }
            proc = subprocess.run(["bash", "-c", run_script], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("Could not resolve or fetch base-ref", proc.stdout + proc.stderr)

    def test_action_fails_on_malformed_files_input_unmatched_quote(self) -> None:
        verify_step = next(s for s in self.doc["runs"]["steps"] if s.get("id") == "verify")
        run_script = verify_step["run"]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sample = tmp_path / "sample-gitops"
            sample.mkdir()
            _git(sample, "init", "-b", "main")
            _git(sample, "config", "user.name", "Test User")
            _git(sample, "config", "user.email", "test@example.com")
            deploy = sample / "clusters" / "dev-east" / "checkout" / "deploy.yaml"
            deploy.parent.mkdir(parents=True, exist_ok=True)
            deploy.write_text("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm\n", encoding="utf-8")
            _git(sample, "add", ".")
            _git(sample, "commit", "-m", "chore: baseline")
            base_sha = _git(sample, "rev-parse", "HEAD")

            env = {
                **os.environ,
                "ACTION_PATH": str(ACTION_FILE.parent),
                "INPUT_REPO_ROOT": str(sample),
                "INPUT_BASE_REF": base_sha,
                "INPUT_HEAD_REF": "HEAD",
                "INPUT_FILES": "clusters/dev-east/'unclosed.yaml",
                "INPUT_KNOWLEDGE_ROOT": "",
                "INPUT_FAIL_ON": "block",
                "INPUT_MAX_RISK": "",
                "INPUT_POST_MERGE_MARKER": "false",
                "INPUT_POST_MERGE_MODE": "report",
                "INPUT_WRITE_SUMMARY": "false",
                "INPUT_REPORT_PATH": str(tmp_path / "report.json"),
                "RUNNER_TEMP_DIR": str(tmp_path),
            }
            proc = subprocess.run(["bash", "-c", run_script], env=env, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0, "malformed files input must fail rather than fall back to base-ref")
            self.assertFalse((tmp_path / "report.json").exists())


if __name__ == "__main__":
    unittest.main()
