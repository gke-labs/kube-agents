"""Tests for automerge_blockers.py and GitHubForge.branch_protection."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import automerge_blockers as ab
from providers import AVAILABLE, forge_error


def _protection_answer(
    *,
    branch="main",
    allow_auto_merge=True,
    status="none",
    reason="",
    approvals=0,
    codeowners=False,
    bypass=False,
    rulesets_status="none",
    rulesets_reason="",
):
    return {
        "branch": branch,
        "allowAutoMerge": allow_auto_merge,
        "protection": {
            "status": status,
            "reason": reason,
            "requiredApprovals": approvals,
            "requireCodeOwners": codeowners,
            "hasBypassActors": bypass,
            "rulesetsStatus": rulesets_status,
            "rulesetsReason": rulesets_reason,
        },
    }


class TestWorkflowDetection(unittest.TestCase):
    def setUp(self):
        self.tree = Path(tempfile.mkdtemp())

    def test_detects_github_workflow_with_automerge_label(self):
        wf = self.tree / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "merge.yml").write_text(
            "on:\n  pull_request:\njobs:\n  auto:\n    if: contains(github.event.pull_request.labels.*.name, 'kube-agents:auto-merge')\n"
        )
        self.assertTrue(ab.has_merge_workflow(self.tree))

    def test_ignores_comment_only_and_inline_comment_reference(self):
        wf = self.tree / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yml").write_text(
            "# TODO: add kube-agents:auto-merge handler\n"
            "on: push  # TODO: wire kube-agents:auto-merge\n"
            'on: "push" # TODO: add kube-agents:auto-merge\n'
            "name: 'ci' # TODO: add kube-agents/auto-merge\n"
            "name: Don't auto-merge yet # TODO: kube-agents:auto-merge\n"
        )
        self.assertFalse(ab.has_merge_workflow(self.tree))

    def test_matches_marker_after_quoted_hash_or_mid_word_hash(self):
        wf = self.tree / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "merge.yml").write_text('run: echo "foo # bar" && echo "kube-agents:auto-merge"\n')
        self.assertTrue(ab.has_merge_workflow(self.tree))
        (wf / "merge.yml").write_text(
            'run: if [[ ${LABEL#prefix} == "kube-agents:auto-merge" ]]; then gh pr merge --auto; fi\n'
        )
        self.assertTrue(ab.has_merge_workflow(self.tree))

    def test_detects_gitlab_ci_commit_status_check(self):
        (self.tree / ".gitlab-ci.yml").write_text(
            "merge:\n  script:\n    - check_status kube-agents/auto-merge\n"
        )
        self.assertTrue(ab.has_merge_workflow(self.tree))

    def test_rejects_symlink_parent_directory(self):
        outside = Path(tempfile.mkdtemp())
        wf_outside = outside / "workflows"
        wf_outside.mkdir()
        (wf_outside / "merge.yml").write_text("if: 'kube-agents:auto-merge'\n")
        (self.tree / ".github").symlink_to(outside)
        self.assertFalse(ab.has_merge_workflow(self.tree))

    def test_absent_workflows_returns_false(self):
        self.assertFalse(ab.has_merge_workflow(self.tree))


class TestBlockerCheck(unittest.TestCase):
    def setUp(self):
        self.tree = Path(tempfile.mkdtemp())

    def _add_workflow(self):
        wf = self.tree / ".github" / "workflows"
        wf.mkdir(parents=True, exist_ok=True)
        (wf / "merge.yaml").write_text("if: github.event.label.name == 'kube-agents:auto-merge'\n")

    def test_clear_when_unprotected_and_workflow_present(self):
        self._add_workflow()
        report = ab.check(self.tree, "main", lambda verb, payload: _protection_answer())
        self.assertEqual(report.status, ab.STATUS_CLEAR)
        self.assertEqual(report.summary, "")
        self.assertEqual(report.pr_note, "")

    def test_reports_codeowners_and_approvals_and_missing_workflow(self):
        ans = _protection_answer(status="ok", approvals=1, codeowners=True)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_BLOCKED)
        self.assertEqual(
            report.summary,
            "Won't merge on its own: main needs 1 approval from CODEOWNERS; no workflow for kube-agents:auto-merge",
        )
        self.assertIn(ab.SETUP_DOC_URL, report.pr_note)

    def test_reports_bypass_actors_and_disabled_automerge(self):
        self._add_workflow()
        ans = _protection_answer(status="ok", approvals=2, bypass=True, allow_auto_merge=False)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_BLOCKED)
        self.assertEqual(
            report.summary,
            "Won't merge on its own: main needs 2 approvals (bypass configured)",
        )
        self.assertEqual(report.blockers, ("main needs 2 approvals (bypass configured)",))
        self.assertEqual(report.warnings, (ab.AUTOMERGE_SETTING_NOTE,))
        self.assertIn(f"(Also: {ab.AUTOMERGE_SETTING_NOTE}.)", report.pr_note)

    def test_disabled_automerge_is_a_note_where_a_workflow_merges(self):
        self._add_workflow()
        ans = _protection_answer(allow_auto_merge=False)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_CLEAR)
        self.assertEqual(report.blockers, ())
        self.assertEqual(report.summary, "")
        self.assertEqual(report.warnings, (ab.AUTOMERGE_SETTING_NOTE,))
        self.assertEqual(
            report.pr_note,
            f"**Unattended merge check:** {ab.AUTOMERGE_SETTING_NOTE}. See [automation rules setup]({ab.SETUP_DOC_URL}).",
        )

    def test_disabled_automerge_stays_a_blocker_without_a_workflow(self):
        ans = _protection_answer(allow_auto_merge=False)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_BLOCKED)
        self.assertEqual(report.blockers, ("auto-merge disabled", "no workflow for kube-agents:auto-merge"))
        self.assertEqual(
            report.summary,
            "Won't merge on its own: auto-merge disabled; no workflow for kube-agents:auto-merge",
        )
        self.assertEqual(report.warnings, ())

    def test_disabled_automerge_stays_a_blocker_where_the_workflow_uses_the_forge_setting(self):
        wf = self.tree / ".github" / "workflows"
        wf.mkdir(parents=True)
        ans = _protection_answer(allow_auto_merge=False)
        for body in (
            'run: if [[ $LABEL == "kube-agents:auto-merge" ]]; then gh pr merge --auto --squash "$PR"; fi\n',
            "if: github.event.label.name == 'kube-agents:auto-merge'\nrun: gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }'\n",
            "if: github.event.label.name == 'kube-agents:auto-merge'\nuses: peter-evans/enable-pull-request-automerge@v3\n",
        ):
            with self.subTest(body=body):
                (wf / "merge.yml").write_text(body)
                self.assertTrue(ab.uses_forge_automerge(self.tree))
                report = ab.check(self.tree, "main", lambda verb, payload: ans)
                self.assertEqual(report.status, ab.STATUS_BLOCKED)
                self.assertEqual(report.summary, "Won't merge on its own: auto-merge disabled")
                self.assertEqual(report.warnings, ())

    def test_forge_automerge_use_in_another_workflow_file_keeps_the_blocker(self):
        wf = self.tree / ".github" / "workflows"
        wf.mkdir(parents=True)
        # The labelled workflow hands the merge to a second file, which uses the forge's auto-merge.
        (wf / "gate.yml").write_text(
            "if: github.event.label.name == 'kube-agents:auto-merge'\nuses: ./.github/workflows/do-merge.yml\n"
        )
        (wf / "do-merge.yml").write_text('run: gh pr merge "$PR" --squash --auto\n')
        self.assertTrue(ab.uses_forge_automerge(self.tree))
        ans = _protection_answer(allow_auto_merge=False)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_BLOCKED)
        self.assertEqual(report.summary, "Won't merge on its own: auto-merge disabled")

    def test_forge_automerge_use_ignores_comments_and_look_alike_flags(self):
        wf = self.tree / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "merge.yml").write_text(
            "if: github.event.label.name == 'kube-agents:auto-merge'\n"
            "# run: gh pr merge --auto\n"
            "run: terraform apply --auto-approve && git pull --rebase --autostash\n"
            'run: gh api -X PUT "repos/$REPO/pulls/$PR/merge"\n'
        )
        self.assertFalse(ab.uses_forge_automerge(self.tree))
        ans = _protection_answer(allow_auto_merge=False)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_CLEAR)
        self.assertEqual(report.warnings, (ab.AUTOMERGE_SETTING_NOTE,))

    def test_disabled_automerge_note_stays_out_of_the_unreadable_summary(self):
        self._add_workflow()
        ans = _protection_answer(status="unreadable", reason="HTTP 403", allow_auto_merge=False)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_UNREADABLE)
        self.assertEqual(
            report.summary,
            "Could not verify unattended merge: branch protection unreadable on main (missing admin read access)",
        )
        self.assertEqual(
            report.warnings,
            ("branch protection unreadable on main (missing admin read access)", ab.AUTOMERGE_SETTING_NOTE),
        )
        self.assertIn(f"(Also: {ab.AUTOMERGE_SETTING_NOTE}.)", report.pr_note)

    def test_three_blockers_with_bypass_stay_within_slack_home_line_limit(self):
        ans = _protection_answer(status="ok", approvals=1, codeowners=True, bypass=True, allow_auto_merge=False)
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertLessEqual(len(report.summary), 150)

    def test_reports_unreadable_protection_without_guessing(self):
        self._add_workflow()
        ans = _protection_answer(status="unreadable", reason="HTTP 403", rulesets_status="unreadable", rulesets_reason="HTTP 403")
        report = ab.check(self.tree, "main", lambda verb, payload: ans)
        self.assertEqual(report.status, ab.STATUS_UNREADABLE)
        self.assertEqual(
            report.summary,
            "Could not verify unattended merge: branch protection or rulesets unreadable on main (missing admin read access)",
        )
        self.assertIn(ab.SETUP_DOC_URL, report.pr_note)

    def test_forge_exception_produces_unreadable_warning_never_crashes(self):
        self._add_workflow()

        def failing(verb, payload):
            raise RuntimeError("unsupported")

        report = ab.check(self.tree, "main", failing)
        self.assertEqual(report.status, ab.STATUS_UNREADABLE)
        self.assertEqual(report.summary, "Could not verify unattended merge: branch protection unreadable on main")

    def test_malformed_forge_answer_produces_unreadable_not_clear(self):
        self._add_workflow()
        for bad in (None, {}, {"branch": "main"}):
            with self.subTest(bad=bad):
                report = ab.check(self.tree, "main", lambda verb, payload: bad)
                self.assertEqual(report.status, ab.STATUS_UNREADABLE)
                self.assertIn("branch protection unreadable on main", report.summary)


class TestGitHubBranchProtection(unittest.TestCase):
    def setUp(self):
        self.forge = next(cls for cls in AVAILABLE if cls.name == "github")()

    def test_reads_classic_protection_and_rulesets(self):
        def api(method, path, **kwargs):
            if path == "repos/org/infra":
                return {"allow_auto_merge": True}
            if path == "repos/org/infra/branches/main":
                return {"name": "main", "protected": True}
            if path == "repos/org/infra/branches/main/protection":
                return {
                    "required_pull_request_reviews": {
                        "required_approving_review_count": 1,
                        "require_code_owner_reviews": False,
                        "bypass_pull_request_allowances": {"users": [], "teams": [], "apps": []},
                    }
                }
            if path == "repos/org/infra/rules/branches/main":
                return [
                    {
                        "type": "pull_request",
                        "ruleset_id": 42,
                        "parameters": {
                            "required_approving_review_count": 2,
                            "require_code_owner_review": True,
                        },
                    }
                ]
            if path == "repos/org/infra/rulesets/42":
                return {"id": 42, "bypass_actors": [{"actor_id": 1, "actor_type": "RepositoryRole"}]}
            raise AssertionError(path)

        res = self.forge.branch_protection(api, "org/infra", {"branch": "main"})
        self.assertTrue(res["allowAutoMerge"])
        prot = res["protection"]
        self.assertEqual(prot["status"], "ok")
        self.assertEqual(prot["rulesetsStatus"], "ok")
        self.assertEqual(prot["requiredApprovals"], 2)
        self.assertTrue(prot["requireCodeOwners"])
        self.assertTrue(prot["hasBypassActors"])

    def test_skips_classic_protection_when_branch_reports_unprotected(self):
        def api(method, path, **kwargs):
            if path == "repos/org/infra":
                return {"allow_auto_merge": True}
            if path == "repos/org/infra/branches/main":
                return {"name": "main", "protected": False}
            if path == "repos/org/infra/rules/branches/main":
                return []
            raise AssertionError(path)

        res = self.forge.branch_protection(api, "org/infra", {"branch": "main"})
        self.assertTrue(res["allowAutoMerge"])
        self.assertEqual(res["protection"]["status"], "none")
        self.assertEqual(res["protection"]["rulesetsStatus"], "none")

    def test_handles_unprotected_404_distinct_from_forbidden_403(self):
        def api(method, path, **kwargs):
            if path == "repos/org/infra":
                return {"allow_auto_merge": False}
            if path == "repos/org/infra/branches/main":
                return {"name": "main", "protected": True}
            if path == "repos/org/infra/branches/main/protection":
                raise forge_error(404, "Branch not protected")
            if path == "repos/org/infra/rules/branches/main":
                raise forge_error(403, "Resource not accessible by integration")
            raise AssertionError(path)

        res = self.forge.branch_protection(api, "org/infra", {"branch": "main"})
        self.assertFalse(res["allowAutoMerge"])
        self.assertEqual(res["protection"]["status"], "none")
        self.assertEqual(res["protection"]["rulesetsStatus"], "unreadable")
        self.assertEqual(res["protection"]["rulesetsReason"], "HTTP 403")

    def test_handles_generic_404_as_unreadable(self):
        def api(method, path, **kwargs):
            if path == "repos/org/infra":
                raise forge_error(404, "Not Found")
            if path == "repos/org/infra/branches/main":
                raise forge_error(404, "Not Found")
            if path == "repos/org/infra/branches/main/protection":
                raise forge_error(404, "Not Found")
            if path == "repos/org/infra/rules/branches/main":
                raise forge_error(404, "Not Found")
            raise AssertionError(path)

        res = self.forge.branch_protection(api, "org/infra", {"branch": "main"})
        self.assertIsNone(res["allowAutoMerge"])
        self.assertEqual(res["protection"]["status"], "unreadable")
        self.assertEqual(res["protection"]["rulesetsStatus"], "unreadable")


if __name__ == "__main__":
    unittest.main()
