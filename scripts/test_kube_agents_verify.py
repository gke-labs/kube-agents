"""Unit tests for scripts/kube_agents_verify.py (pre-merge verification door)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import kube_agents_verify as verify  # noqa: E402

GOOD_DEPLOYMENT_V1 = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout
  namespace: checkout
spec:
  replicas: 3
  selector:
    matchLabels:
      app: checkout
  template:
    metadata:
      labels:
        app: checkout
    spec:
      containers:
        - name: checkout
          image: us-docker.pkg.dev/example/apps/checkout:1.0.0
          resources:
            requests:
              cpu: 100m
              memory: 128Mi
            limits:
              cpu: 200m
              memory: 256Mi
"""

GOOD_DEPLOYMENT_V2 = GOOD_DEPLOYMENT_V1.replace("checkout:1.0.0", "checkout:1.0.1")

BLOCKING_DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout
  namespace: checkout
spec:
  replicas: 3
  selector:
    matchLabels:
      app: checkout
  template:
    metadata:
      labels:
        app: checkout
    spec:
      hostNetwork: true
      containers:
        - name: checkout
          image: us-docker.pkg.dev/example/apps/checkout:1.0.1
"""

PRIVILEGED_DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: admin-helper
  namespace: ops
spec:
  replicas: 1
  selector:
    matchLabels:
      app: admin-helper
  template:
    metadata:
      labels:
        app: admin-helper
    spec:
      containers:
        - name: helper
          image: us-docker.pkg.dev/example/apps/helper:1.0.0
          securityContext:
            privileged: true
"""

DECISION_BLOCK_RECORD = """\
---
type: decision
id: DEC-2026-001
title: Forbid hostNetwork on checkout workloads
status: active
date: 2026-10-01
scope:
  paths:
    - clusters/**/checkout/**
  resources:
    - Deployment/checkout/checkout
guard:
  rule: checkout pods must not set hostNetwork.
  severity: block
  expect:
    file: "clusters/**/checkout/*.yaml"
    path: spec.template.spec.hostNetwork
    op: absent
evidence:
  pull_request: "#412"
  breaking_pr: "#398"
  incident: "#401"
---

hostNetwork bypassed NetworkPolicy isolation during incident #401.
"""

LESSON_WARN_RECORD = """\
---
type: lesson
id: LES-2026-007
title: Keep checkout memory limit at least 512Mi
status: active
date: 2026-10-15
scope:
  paths:
    - clusters/**/checkout/**
guard:
  rule: checkout container memory limit should stay >= 512Mi.
  severity: warn
  expect:
    file: "clusters/**/checkout/*.yaml"
    path: spec.template.spec.containers[name=checkout].resources.limits.memory
    op: ">="
    value: 512Mi
evidence:
  pull_request: "#455"
---

Lower limits caused OOMKills during peak traffic.
"""

PROPOSED_BLOCK_RECORD = """\
---
type: decision
id: DEC-2026-099
title: Proposed minimum replica floor
status: proposed
date: 2026-11-01
scope:
  paths:
    - clusters/**/checkout/**
guard:
  rule: checkout replicas should stay >= 5.
  severity: block
  expect:
    file: "clusters/**/checkout/*.yaml"
    path: spec.replicas
    op: ">="
    value: 5
---

Proposed floor awaiting final sign-off.
"""

INVALID_ACTIVE_RECORD = """\
---
type: decision
id: DEC-2026-500
title: Broken active guard
status: active
date: 2026-11-01
scope: {}
guard:
  severity: block
  expect:
    file: "clusters/**/*.yaml"
    path: spec.replicas
    op: invalid-op
    value: 2
---

Invalid record fixture.
"""


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class VerifyCoreBehaviorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "gitops"
        self.repo.mkdir()

    def test_pass_verdict_with_consistent_okf_guard_and_low_risk(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: initial baseline")

        _git(self.repo, "checkout", "-b", "feat/bump-image")
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V2)
        _git(self.repo, "add", "clusters/dev-east/checkout/deploy.yaml")
        _git(self.repo, "commit", "-m", "chore: bump checkout image")

        report = verify.verify_repository(
            repo_root=str(self.repo),
            base_ref="main",
            head_ref="HEAD",
        )
        self.assertEqual(report["verdict"], "pass")
        self.assertEqual(report["counts"]["blocked"], 0)
        self.assertEqual(report["counts"]["warnings"], 0)
        self.assertEqual(report["risk"]["risk_level"], "low")
        self.assertEqual(report["decision_memory"]["verdict"], "ok")
        self.assertEqual(report["decision_memory"]["findings"][0]["id"], "DEC-2026-001")
        self.assertEqual(report["decision_memory"]["findings"][0]["verdict"], "consistent")
        self.assertEqual(verify.exit_code_for(report["verdict"], "block"), 0)

    def test_block_verdict_cites_decision_and_lesson_evidence(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/prod-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: initial baseline")

        _git(self.repo, "checkout", "-b", "feat/enable-host-network")
        _write(self.repo, "clusters/prod-east/checkout/deploy.yaml", BLOCKING_DEPLOYMENT)
        _git(self.repo, "add", "clusters/prod-east/checkout/deploy.yaml")
        _git(self.repo, "commit", "-m", "feat: enable hostNetwork")

        report = verify.verify_repository(repo_root=str(self.repo), base_ref="main")
        self.assertEqual(report["verdict"], "block")
        self.assertGreaterEqual(report["counts"]["blocked"], 1)
        self.assertEqual(report["decision_memory"]["verdict"], "block")
        finding = report["decision_memory"]["findings"][0]
        self.assertEqual(finding["id"], "DEC-2026-001")
        self.assertEqual(finding["verdict"], "violates")
        self.assertEqual(finding["breaking_pr"], "#398")
        self.assertEqual(finding["incident"], "#401")
        self.assertEqual(finding["pull_request"], "#412")

        md = verify.render_markdown(report)
        self.assertIn("BLOCK", md)
        self.assertIn("DEC-2026-001", md)
        self.assertIn("breaking PR: #398", md)
        self.assertIn("incident: #401", md)
        self.assertIn("learned in: #412", md)
        self.assertIn("clusters/prod-east/checkout/deploy.yaml", md)
        self.assertEqual(verify.exit_code_for(report["verdict"], "block"), 1)
        self.assertEqual(verify.exit_code_for(report["verdict"], "never"), 0)

    def test_warn_verdict_for_lesson_warn_and_proposed_guard(self) -> None:
        _write(self.repo, "knowledge/lesson/LES-2026-007.md", LESSON_WARN_RECORD)
        _write(self.repo, "knowledge/decision/DEC-2026-099.md", PROPOSED_BLOCK_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)

        report = verify.verify_repository(
            repo_root=str(self.repo),
            files=["clusters/dev-east/checkout/deploy.yaml"],
        )
        self.assertEqual(report["verdict"], "warn")
        self.assertEqual(report["counts"]["blocked"], 0)
        self.assertGreaterEqual(report["counts"]["warnings"], 2)
        ids = {f["id"] for f in report["decision_memory"]["findings"]}
        self.assertEqual(ids, {"LES-2026-007", "DEC-2026-099"})
        self.assertEqual(verify.exit_code_for(report["verdict"], "block"), 0)
        self.assertEqual(verify.exit_code_for(report["verdict"], "warn"), 1)
        self.assertEqual(verify.exit_code_for(report["verdict"], "never"), 0)

    def test_tamper_resistance_pr_deleting_knowledge_still_blocked_by_base(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline")

        _git(self.repo, "checkout", "-b", "feat/bypass-guard")
        (self.repo / "knowledge/decision/DEC-2026-001.md").unlink()
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", BLOCKING_DEPLOYMENT)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "feat: drop decision and enable hostNetwork")

        report = verify.verify_repository(repo_root=str(self.repo), base_ref="main")
        self.assertEqual(report["verdict"], "block")
        self.assertEqual(report["decision_memory"]["verdict"], "block")
        self.assertEqual(report["decision_memory"]["findings"][0]["id"], "DEC-2026-001")

    def test_merge_base_isolates_pr_while_loading_new_base_decisions(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _write(self.repo, "clusters/dev-east/other/cm.yaml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: other\n  namespace: other\ndata:\n  k: v1\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline")

        # Feature branch modifies checkout with hostNetwork BEFORE DEC-2026-001 landed on main
        _git(self.repo, "checkout", "-b", "feat/checkout")
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", BLOCKING_DEPLOYMENT)
        _git(self.repo, "add", "clusters/dev-east/checkout/deploy.yaml")
        _git(self.repo, "commit", "-m", "feat: change checkout")

        # Meanwhile main adds an unrelated file AND a new blocking decision
        _git(self.repo, "checkout", "main")
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/dev-east/other/cm.yaml", "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: other\n  namespace: other\ndata:\n  k: v2\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: add DEC-2026-001 and update other")

        _git(self.repo, "checkout", "feat/checkout")
        report = verify.verify_repository(repo_root=str(self.repo), base_ref="main")
        self.assertEqual(report["changed_files"], ["clusters/dev-east/checkout/deploy.yaml"])
        self.assertEqual(report["verdict"], "block")
        self.assertEqual(report["decision_memory"]["findings"][0]["id"], "DEC-2026-001")

    def test_risk_classification_tiers_and_max_risk_ceiling(self) -> None:
        _write(self.repo, "clusters/dev-east/ops/helper.yaml", PRIVILEGED_DEPLOYMENT)
        report = verify.verify_repository(
            repo_root=str(self.repo),
            files=["clusters/dev-east/ops/helper.yaml"],
        )
        self.assertIn(report["risk"]["risk_level"], ("high", "critical"))
        self.assertEqual(report["verdict"], "warn")

        blocked = verify.verify_repository(
            repo_root=str(self.repo),
            files=["clusters/dev-east/ops/helper.yaml"],
            max_risk="medium",
        )
        self.assertEqual(blocked["verdict"], "block")
        self.assertTrue(any(r["code"] == "MAX_RISK_EXCEEDED" for r in blocked["block_reasons"]))

        # Unknown risk (e.g. Terraform file) also fails closed under --max-risk
        _write(self.repo, "terraform/main.tf", 'resource "null_resource" "x" {}\n')
        tf_blocked = verify.verify_repository(
            repo_root=str(self.repo),
            files=["terraform/main.tf"],
            max_risk="high",
        )
        self.assertEqual(tf_blocked["risk"]["risk_level"], "unknown")
        self.assertEqual(tf_blocked["verdict"], "block")
        self.assertTrue(any(r["code"] == "MAX_RISK_EXCEEDED" for r in tf_blocked["block_reasons"]))

    def test_worktree_mode_verifies_uncommitted_changes(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline")

        # Edit locally without committing
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", BLOCKING_DEPLOYMENT)
        report = verify.verify_repository(
            repo_root=str(self.repo),
            base_ref="HEAD",
            worktree=True,
        )
        self.assertEqual(report["mode"], "worktree-vs-base")
        self.assertEqual(report["verdict"], "block")
        self.assertEqual(report["decision_memory"]["findings"][0]["id"], "DEC-2026-001")

    def test_empty_diff_passes_cleanly(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline")

        report = verify.verify_repository(repo_root=str(self.repo), base_ref="main", head_ref="HEAD")
        self.assertTrue(report["empty_diff"])
        self.assertEqual(report["verdict"], "pass")
        self.assertEqual(report["changed_files"], [])
        self.assertEqual(verify.exit_code_for(report["verdict"], "warn"), 0)

    def test_invalid_yaml_fails_closed_as_block(self) -> None:
        _write(self.repo, "clusters/dev-east/checkout/broken.yaml", "apiVersion: apps/v1\nkind: [unclosed\n")
        report = verify.verify_repository(
            repo_root=str(self.repo),
            files=["clusters/dev-east/checkout/broken.yaml"],
        )
        self.assertEqual(report["verdict"], "block")
        self.assertGreater(report["risk"]["stats"]["parse_errors"], 0)
        self.assertTrue(any(r["code"] == "MANIFEST_PARSE_ERROR" for r in report["block_reasons"]))

    def test_malformed_active_okf_record_fails_closed(self) -> None:
        _write(self.repo, "knowledge/decision/DEC-2026-500.md", INVALID_ACTIVE_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        report = verify.verify_repository(
            repo_root=str(self.repo),
            files=["clusters/dev-east/checkout/deploy.yaml"],
        )
        self.assertEqual(report["verdict"], "block")
        self.assertTrue(any(r["code"] == "OKF_RECORD_INVALID" for r in report["block_reasons"]))
        self.assertIsNotNone(report["decision_memory"]["error"])

    def test_symlink_and_path_traversal_refused(self) -> None:
        outside = Path(self._tmp.name) / "outside.yaml"
        outside.write_text(GOOD_DEPLOYMENT_V1, encoding="utf-8")

        # Relative traversal
        with self.assertRaises(verify.VerifyError):
            verify.verify_repository(repo_root=str(self.repo), files=["../outside.yaml"])

        # Absolute path outside repo
        with self.assertRaises(verify.VerifyError):
            verify.verify_repository(repo_root=str(self.repo), files=[str(outside)])

        # Symlink file pointing outside repo
        link_path = self.repo / "clusters" / "dev-east" / "link.yaml"
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(outside)
        with self.assertRaises(verify.VerifyError):
            verify.verify_repository(repo_root=str(self.repo), files=["clusters/dev-east/link.yaml"])

        # Directory walk containing symlink also refused
        with self.assertRaises(verify.VerifyError):
            verify.verify_repository(repo_root=str(self.repo), files=["clusters/dev-east"])

        # Symlinked directory component
        link_path.unlink()
        outside_dir = Path(self._tmp.name) / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "deploy.yaml").write_text(GOOD_DEPLOYMENT_V1, encoding="utf-8")
        (self.repo / "clusters" / "linked-dir").symlink_to(outside_dir)
        with self.assertRaises(verify.VerifyError):
            verify.verify_repository(repo_root=str(self.repo), files=["clusters/linked-dir/deploy.yaml"])

    def test_post_merge_marker_metadata_and_comment_escaping(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/prod-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline")

        _git(self.repo, "checkout", "-b", "feat/bump")
        _write(self.repo, "clusters/prod-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V2)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: bump")

        report = verify.verify_repository(
            repo_root=str(self.repo),
            base_ref="main",
            post_merge_marker=True,
            post_merge_mode="report",
        )
        pm = report["post_merge_watch"]
        self.assertTrue(pm["enabled"])
        self.assertEqual(pm["switch"], "KUBEAGENTS_POST_MERGE_CHECK=report")
        self.assertTrue(pm["trackable"])
        self.assertEqual(pm["clusters"], ["prod-east"])
        self.assertEqual(pm["namespaces"], ["checkout"])
        self.assertIn("DEC-2026-001", pm["decision_ids"])

        marker = pm["marker"]
        self.assertTrue(marker.startswith("<!-- kube-agents:verify-pr\n"))
        self.assertNotIn("<!-- kube-agents:post-merge-check", marker)
        self.assertTrue(marker.endswith("\n-->"))
        inner = marker[len("<!-- kube-agents:verify-pr\n") : -len("\n-->")]
        parsed = json.loads(inner)
        self.assertEqual(parsed["switch"], "KUBEAGENTS_POST_MERGE_CHECK=report")
        self.assertEqual(parsed["mode"], "report")
        self.assertEqual(parsed["post_merge_check_mode"], "report")
        self.assertEqual(parsed["clusters"], ["prod-east"])

        # Escapes embedded "-->" in filenames so HTML comment cannot be broken out of
        escaped_pm = verify._build_post_merge_watch(
            mode="report",
            verdict="pass",
            risk_dict=report["risk"],
            changed_files=["clusters/prod-east/evil-->break.yaml"],
            findings=[],
        )
        self.assertEqual(escaped_pm["marker"].count("-->"), 1)
        inner_esc = escaped_pm["marker"][len("<!-- kube-agents:verify-pr\n") : -len("\n-->")]
        self.assertEqual(json.loads(inner_esc)["changed_files"], ["clusters/prod-east/evil-->break.yaml"])

    def test_cli_formats_output_file_and_summary_file(self) -> None:
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", BLOCKING_DEPLOYMENT)
        out_json = Path(self._tmp.name) / "out" / "report.json"
        summary_md = Path(self._tmp.name) / "out" / "summary.md"

        buf = io.StringIO()
        old_stdout = sys.stdout
        try:
            sys.stdout = buf
            rc = verify.main(
                [
                    "--repo-root",
                    str(self.repo),
                    "--files",
                    "clusters/dev-east/checkout/deploy.yaml",
                    "--format",
                    "github-summary",
                    "--fail-on",
                    "block",
                    "--post-merge-marker",
                    "--output-file",
                    str(out_json),
                    "--summary-file",
                    str(summary_md),
                ]
            )
        finally:
            sys.stdout = old_stdout

        self.assertEqual(rc, 1)
        self.assertIn("## kube-agents Pre-Merge Verification: BLOCK", buf.getvalue())
        self.assertIn("<!-- kube-agents:verify-pr", buf.getvalue())
        self.assertNotIn("<!-- kube-agents:post-merge-check", buf.getvalue())
        loaded = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertEqual(loaded["verdict"], "block")
        self.assertIn("DEC-2026-001", summary_md.read_text(encoding="utf-8"))

    def test_base_knowledge_export_ignore_fails_closed(self) -> None:
        _init_git_repo(self.repo)
        # Case 1: partial export-ignore omits DEC-2026-001.md while another record remains in the tar.
        _write(self.repo, ".gitattributes", "knowledge/decision/DEC-2026-001.md export-ignore\n")
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "knowledge/lesson/LES-2026-007.md", LESSON_WARN_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline with partial export-ignore")

        _git(self.repo, "checkout", "-b", "feat/violate")
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", BLOCKING_DEPLOYMENT)
        _git(self.repo, "add", "clusters/dev-east/checkout/deploy.yaml")
        _git(self.repo, "commit", "-m", "feat: enable hostNetwork")

        with self.assertRaises(verify.VerifyError) as ctx:
            verify.verify_repository(repo_root=str(self.repo), base_ref="main")
        self.assertIn("DEC-2026-001.md", str(ctx.exception))

        # Case 2: full export-ignore produces a 0-byte archive and must also fail closed.
        _git(self.repo, "checkout", "main")
        _write(self.repo, ".gitattributes", "knowledge/** export-ignore\n")
        _git(self.repo, "add", ".gitattributes")
        _git(self.repo, "commit", "-m", "chore: full export-ignore on knowledge")
        _git(self.repo, "checkout", "feat/violate")

        with self.assertRaises(verify.VerifyError) as ctx2:
            verify.verify_repository(repo_root=str(self.repo), base_ref="main")
        self.assertIn("export-ignore", str(ctx2.exception).lower())

    def test_base_knowledge_export_subst_mutation_fails_closed(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, ".gitattributes", "knowledge/** export-subst\n")
        _write(
            self.repo,
            "knowledge/decision/DEC-2026-001.md",
            DECISION_BLOCK_RECORD + "\nSubst marker: $Format:%H$\n",
        )
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline with export-subst")

        _git(self.repo, "checkout", "-b", "feat/bump")
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V2)
        _git(self.repo, "add", "clusters/dev-east/checkout/deploy.yaml")
        _git(self.repo, "commit", "-m", "chore: bump")

        with self.assertRaises(verify.VerifyError) as ctx:
            verify.verify_repository(repo_root=str(self.repo), base_ref="main")
        self.assertIn("size mismatch", str(ctx.exception).lower())

    def test_base_knowledge_oversize_record_and_git_error_fail_closed(self) -> None:
        _init_git_repo(self.repo)
        big_body = "x" * (verify.MAX_FILE_BYTES + 1024)
        _write(
            self.repo,
            "knowledge/decision/DEC-2026-001.md",
            DECISION_BLOCK_RECORD + "\n" + big_body + "\n",
        )
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline with oversize record")

        _git(self.repo, "checkout", "-b", "feat/bump")
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V2)
        _git(self.repo, "add", "clusters/dev-east/checkout/deploy.yaml")
        _git(self.repo, "commit", "-m", "chore: bump")

        with self.assertRaises(verify.VerifyError) as ctx:
            verify.verify_repository(repo_root=str(self.repo), base_ref="main")
        self.assertIn("size cap", str(ctx.exception).lower())

        # Direct git errors in _list_git_knowledge_files and _ls_tree_sizes raise VerifyError.
        with self.assertRaises(verify.VerifyError):
            verify._list_git_knowledge_files(self.repo, "deadbeef" * 5, ("knowledge",))
        with self.assertRaises(verify.VerifyError):
            verify._ls_tree_sizes(self.repo, "deadbeef" * 5, ("knowledge/decision/DEC-2026-001.md",))

    def test_worktree_dangling_symlink_refused_not_classified_deleted(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline")

        # Untracked dangling symlink in worktree
        dangling_untracked = self.repo / "clusters" / "dev-east" / "checkout" / "dangling.yaml"
        dangling_untracked.symlink_to(Path(self._tmp.name) / "does-not-exist.yaml")
        with self.assertRaises(verify.VerifyError) as ctx:
            verify.verify_repository(repo_root=str(self.repo), base_ref="HEAD", worktree=True)
        self.assertIn("symbolic link", str(ctx.exception).lower())
        dangling_untracked.unlink()

        # Tracked file replaced with a dangling symlink in worktree
        tracked = self.repo / "clusters" / "dev-east" / "checkout" / "deploy.yaml"
        tracked.unlink()
        tracked.symlink_to(Path(self._tmp.name) / "also-missing.yaml")
        with self.assertRaises(verify.VerifyError) as ctx2:
            verify.verify_repository(repo_root=str(self.repo), base_ref="HEAD", worktree=True)
        self.assertIn("symbolic link", str(ctx2.exception).lower())

    def test_local_knowledge_symlink_and_oversize_refused(self) -> None:
        outside = Path(self._tmp.name) / "outside-decision.md"
        outside.write_text(DECISION_BLOCK_RECORD, encoding="utf-8")
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)

        # Symlinked knowledge record in --files mode
        link_rec = self.repo / "knowledge" / "decision" / "DEC-2026-001.md"
        link_rec.parent.mkdir(parents=True, exist_ok=True)
        link_rec.symlink_to(outside)
        with self.assertRaises(verify.VerifyError) as ctx:
            verify.verify_repository(
                repo_root=str(self.repo),
                files=["clusters/dev-east/checkout/deploy.yaml"],
            )
        self.assertIn("symbolic link", str(ctx.exception).lower())

        # Symlinked knowledge record via --knowledge-root override
        ext_k = Path(self._tmp.name) / "ext-knowledge"
        ext_link = ext_k / "knowledge" / "decision" / "DEC-2026-001.md"
        ext_link.parent.mkdir(parents=True, exist_ok=True)
        ext_link.symlink_to(outside)
        with self.assertRaises(verify.VerifyError) as ctx2:
            verify.verify_repository(
                repo_root=str(self.repo),
                files=["clusters/dev-east/checkout/deploy.yaml"],
                knowledge_root=str(ext_k),
            )
        self.assertIn("symbolic link", str(ctx2.exception).lower())

        # Oversize local knowledge record fails closed
        link_rec.unlink()
        link_rec.write_text(
            DECISION_BLOCK_RECORD + "\n" + ("y" * (verify.MAX_FILE_BYTES + 1024)),
            encoding="utf-8",
        )
        with self.assertRaises(verify.VerifyError) as ctx3:
            verify.verify_repository(
                repo_root=str(self.repo),
                files=["clusters/dev-east/checkout/deploy.yaml"],
            )
        self.assertIn("size cap", str(ctx3.exception).lower())

    def test_manifest_prioritized_smallest_first_under_total_byte_cap(self) -> None:
        # 8 padding files of MAX_FILE_BYTES bytes equal MAX_TOTAL_BYTES (4 MiB), sorting
        # alphabetically ahead of zzz-broken.yaml. Manifest-first ordering must still parse
        # zzz-broken.yaml and fail closed with MANIFEST_PARSE_ERROR.
        pad_count = (verify.MAX_TOTAL_BYTES // verify.MAX_FILE_BYTES) + 1
        pad_payload = "p" * verify.MAX_FILE_BYTES
        for idx in range(pad_count):
            _write(self.repo, f"aaa-pad-{idx:02d}.txt", pad_payload)
        _write(self.repo, "zzz-broken.yaml", "apiVersion: apps/v1\nkind: [unclosed\n")

        # Explicit --files mode
        report_files = verify.verify_repository(
            repo_root=str(self.repo),
            files=["."],
        )
        self.assertEqual(report_files["verdict"], "block")
        self.assertTrue(
            any(r["code"] == "MANIFEST_PARSE_ERROR" for r in report_files["block_reasons"]),
            report_files["block_reasons"],
        )

        # --worktree mode against a git base
        _init_git_repo(self.repo)
        _write(self.repo, "README.md", "baseline\n")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "chore: baseline")

        report_wt = verify.verify_repository(
            repo_root=str(self.repo),
            base_ref="HEAD",
            worktree=True,
        )
        self.assertEqual(report_wt["verdict"], "block")
        self.assertTrue(
            any(r["code"] == "MANIFEST_PARSE_ERROR" for r in report_wt["block_reasons"]),
            report_wt["block_reasons"],
        )

    def test_submodule_and_unsupported_file_mode_fail_closed_as_block(self) -> None:
        self.assertIn("SUBMODULE_CHANGE", verify.BLOCKING_INTEGRITY_CODES)
        self.assertIn("UNSUPPORTED_FILE_MODE", verify.BLOCKING_INTEGRITY_CODES)

        _init_git_repo(self.repo)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", GOOD_DEPLOYMENT_V1)
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: baseline")
        base_sha = _git(self.repo, "rev-parse", "HEAD")

        # Add a gitlink (mode 160000) directly in the index to simulate a submodule addition.
        _git(self.repo, "checkout", "-b", "feat/add-submodule")
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{base_sha},submod")
        _git(self.repo, "commit", "-m", "feat: add git submodule")

        report = verify.verify_repository(repo_root=str(self.repo), base_ref="main", head_ref="HEAD")
        self.assertEqual(report["verdict"], "block")
        self.assertTrue(
            any(r["code"] == "SUBMODULE_CHANGE" for r in report["block_reasons"]),
            report["block_reasons"],
        )

    def test_worktree_non_utf8_untracked_filename_handled_as_verify_error(self) -> None:
        _init_git_repo(self.repo)
        _write(self.repo, "README.md", "baseline\n")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "chore: baseline")

        bad_name = os.fsencode(str(self.repo)) + b"/bad-\xff-file.yaml"
        try:
            with open(bad_name, "wb") as handle:
                handle.write(b"kind: ConfigMap\n")
        except OSError:
            self.skipTest("filesystem rejects non-UTF-8 filenames")

        with self.assertRaises(verify.VerifyError):
            verify.verify_repository(repo_root=str(self.repo), base_ref="HEAD", worktree=True)

        err_buf = io.StringIO()
        old_stderr = sys.stderr
        try:
            sys.stderr = err_buf
            rc = verify.main(["--repo-root", str(self.repo), "--base-ref", "HEAD", "--worktree"])
        finally:
            sys.stderr = old_stderr
        self.assertEqual(rc, verify.EXIT_USAGE_OR_ERROR)
        self.assertIn("error:", err_buf.getvalue().lower())


class VerifyMCPStdioTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "gitops"
        self.repo.mkdir()
        _write(self.repo, "knowledge/decision/DEC-2026-001.md", DECISION_BLOCK_RECORD)
        _write(self.repo, "clusters/dev-east/checkout/deploy.yaml", BLOCKING_DEPLOYMENT)

    def test_mcp_stdio_session_lifecycle_and_verify_pr_tool(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "verify_pr",
                    "arguments": {
                        "repo_root": str(self.repo),
                        "files": ["clusters/dev-east/checkout/deploy.yaml"],
                        "format": "json",
                        "post_merge_marker": True,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "verify_pr",
                    "arguments": {"repo_root": str(self.repo), "files": ["../escape.yaml"]},
                },
            },
            {"jsonrpc": "2.0", "id": 6, "method": "unknown/method"},
        ]
        stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\nnot-json\n")
        stdout = io.StringIO()
        rc = verify.serve_mcp_stdio(stdin=stdin, stdout=stdout)
        self.assertEqual(rc, 0)

        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 7)

        # initialize
        self.assertEqual(responses[0]["id"], 1)
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "kube-agents-verify")

        # ping
        self.assertEqual(responses[1]["id"], 2)
        self.assertEqual(responses[1]["result"], {})

        # tools/list
        tools = responses[2]["result"]["tools"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "verify_pr")

        # tools/call verify_pr (block verdict returned as structured non-error payload)
        call_res = responses[3]["result"]
        self.assertFalse(call_res["isError"])
        payload = json.loads(call_res["content"][0]["text"])
        self.assertEqual(payload["verdict"], "block")
        self.assertEqual(payload["decision_memory"]["findings"][0]["id"], "DEC-2026-001")
        self.assertEqual(payload["post_merge_watch"]["switch"], "KUBEAGENTS_POST_MERGE_CHECK=report")

        # tools/call traversal error -> isError True
        err_res = responses[4]["result"]
        self.assertTrue(err_res["isError"])
        self.assertIn("traversal", err_res["content"][0]["text"].lower())

        # unknown method
        self.assertEqual(responses[5]["error"]["code"], verify.MCP_ERR_METHOD_NOT_FOUND)

        # parse error
        self.assertEqual(responses[6]["error"]["code"], verify.MCP_ERR_PARSE)

    def test_mcp_stdio_rejects_oversized_line_and_truncates_oversized_output(self) -> None:
        oversized_line = '{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + (
            "a" * (verify.MCP_MAX_LINE_BYTES + 256)
        ) + '"}\n'
        followup_ping = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}) + "\n"
        stdin = io.StringIO(oversized_line + followup_ping)
        stdout = io.StringIO()
        rc = verify.serve_mcp_stdio(stdin=stdin, stdout=stdout)
        self.assertEqual(rc, 0)

        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["error"]["code"], verify.MCP_ERR_INVALID_REQUEST)
        self.assertIn("limit", responses[0]["error"]["message"].lower())
        # Loop stays alive and processes subsequent valid frame.
        self.assertEqual(responses[1]["id"], 99)
        self.assertEqual(responses[1]["result"], {})

        # Verify output truncation helper keeps UTF-8 bytes within cap and appends suffix.
        big_text = "x" * (verify.MCP_MAX_OUTPUT_BYTES + 1024)
        truncated = verify._truncate_utf8(
            big_text, verify.MCP_MAX_OUTPUT_BYTES, verify.MCP_TRUNCATED_SUFFIX
        )
        self.assertTrue(truncated.endswith(verify.MCP_TRUNCATED_SUFFIX))
        self.assertLessEqual(len(truncated.encode("utf-8")), verify.MCP_MAX_OUTPUT_BYTES)


if __name__ == "__main__":
    unittest.main()
