"""Tests for post_merge_stepdown: revert an auto-merged fix that is still broken, and step down."""

import json
import subprocess
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

import automation_rules as ar
import post_merge_stepdown as pms

REPO = "acme/gitops"
RULES = """\
version: 1
automerge:
  allow:
    - fix: no-pdb
      environments: [dev]
"""


class FakeForge:
    def __init__(self, *, state="merged", labels=(ar.AUTOMERGE_LABEL,), comments=(), existing=None,
                 viewer="kube-agents-app[bot]", truncated=False, merge_commit="abc123"):
        self.calls = []
        self.state, self.labels, self.comments = state, list(labels), list(comments)
        self.existing = existing or {}
        self.viewer, self.truncated = viewer, truncated
        self.merge_commit = merge_commit

    def __call__(self, verb, payload):
        self.calls.append((verb, payload))
        if verb == "proposal-view" and payload.get("comments"):
            return {"proposal": {}, "comments": self.comments, "commentsTruncated": self.truncated}
        if verb == "proposal-view" and payload.get("diff"):
            return {"proposal": {}, "diff": "diff --git a/pdb.yaml b/pdb.yaml\n"}
        if verb == "proposal-view":
            return {"proposal": {
                "number": 7, "title": "fix(pdb): add a budget for api", "state": self.state,
                "labels": self.labels, "url": "https://github.com/acme/gitops/pull/7",
                "target": "main", "mergeCommit": self.merge_commit if self.state == "merged" else None,
            }}
        if verb == "identity":
            return {"identity": {"login": self.viewer}}
        if verb == "proposal-list":
            found = self.existing.get(payload["source"])
            return {"proposals": [{"url": found}] if found else []}
        if verb == "proposal-comment":
            return {"comment": {"url": "https://github.com/acme/gitops/pull/7#c1"}}
        raise AssertionError(f"unexpected verb {verb}")

    def verbs(self):
        return [verb for verb, _ in self.calls]


class FakeOpen:
    def __init__(self, fail=()):
        self.opened, self.fail, self.bodies = [], set(fail), []

    def __call__(self, forge, repo, branch, base, title, body, write):
        if branch in self.fail:
            raise pms.StepDownError(f"{branch} broke")
        self.opened.append((branch, base, title))
        self.bodies.append(body)
        return f"https://github.com/acme/gitops/pull/{len(self.opened) + 7}"


def run(forge, opener=None, *, automerge="on", outcome="still_broken"):
    return pms.step_down(
        REPO, 7, "no-pdb", "dev", outcome, automerge=automerge, forge=forge, open_proposal=opener or FakeOpen()
    )


class TestGates(unittest.TestCase):
    def test_switch_not_on_still_reverts_a_labelled_fix_but_adds_no_deny_rule(self):
        # An operator who turns the switch off after a bad auto-merge still gets the revert (#5879).
        for value in ("off", "practice", "garbage"):
            with self.subTest(value):
                forge, opener = FakeForge(), FakeOpen()
                result = run(forge, opener, automerge=value)
                self.assertEqual(result["action"], "stepped-down")
                self.assertEqual([b for b, _, _ in opener.opened], ["platform-agent/revert-7"])
                self.assertIn(f"KUBEAGENTS_AUTOMERGE is {value}", result["refused"]["stepDown"])
                body = [p for v, p in forge.calls if v == "proposal-comment"][0]["body"]
                self.assertIn("I did not change", body)

    def test_switch_not_on_does_nothing_for_an_unlabelled_fix(self):
        forge, opener = FakeForge(labels=["audit:no-pdb"]), FakeOpen()
        self.assertEqual(run(forge, opener, automerge="off")["action"], "none")
        self.assertEqual(opener.opened, [])

    def test_a_comment_that_fails_keeps_the_pull_requests_it_opened(self):
        class RefusingForge(FakeForge):
            def __call__(self, verb, payload):
                if verb == "proposal-comment":
                    raise RuntimeError("403")
                return super().__call__(verb, payload)

        result = run(RefusingForge())
        self.assertEqual(result["action"], "retry")
        self.assertTrue(result["revert"].startswith("https://"))
        self.assertTrue(result["stepDown"].startswith("https://"))
        self.assertEqual(result["errors"], ["comment: 403"])

    def test_the_cli_turns_an_unexpected_forge_error_into_retry(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        out = io.StringIO()
        with mock.patch.object(pms, "step_down", side_effect=RuntimeError("identity: 502")), redirect_stdout(out):
            code = pms.main(["--repo", REPO, "--number", "7", "--kind", "no-pdb", "--environment", "dev",
                             "--outcome", "still_broken"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["action"], "retry")

    def test_other_outcomes_do_nothing(self):
        for outcome in ("verified_fixed", "applied_not_rechecked", "not_applied"):
            with self.subTest(outcome):
                forge = FakeForge()
                self.assertEqual(run(forge, outcome=outcome)["action"], "none")
                self.assertEqual(forge.calls, [])

    def test_not_merged(self):
        forge = FakeForge(state="closed")
        self.assertIn("not merged", run(forge)["reason"])
        self.assertNotIn("proposal-comment", forge.verbs())

    def test_merged_by_a_person(self):
        forge = FakeForge(labels=["audit:no-pdb"])
        result = run(forge)
        self.assertEqual(result["action"], "none")
        self.assertIn("a person merged it", result["reason"])
        self.assertNotIn("proposal-comment", forge.verbs())

    def test_already_stepped_down(self):
        forge = FakeForge(comments=[{"author": "kube-agents-app", "body": f"done\n\n{pms.MARKER}", "url": "u"}])
        opener = FakeOpen()
        result = run(forge, opener)
        self.assertEqual(result["reason"], "already stepped down")
        self.assertEqual(opener.opened, [])

    def test_unknown_viewer_waits(self):
        forge = FakeForge(viewer="")
        self.assertEqual(run(forge)["action"], "retry")
        self.assertNotIn("proposal-comment", forge.verbs())

    def test_truncated_comments_do_not_risk_a_second_comment(self):
        forge, opener = FakeForge(truncated=True), FakeOpen()
        self.assertEqual(run(forge, opener)["action"], "none")
        self.assertEqual(opener.opened, [])

    def test_marker_from_someone_else_does_not_count(self):
        forge = FakeForge(comments=[{"author": "mallory", "body": pms.MARKER, "url": "u"}])
        self.assertEqual(run(forge)["action"], "stepped-down")


class TestStepDown(unittest.TestCase):
    def test_opens_both_and_says_so_once(self):
        forge, opener = FakeForge(), FakeOpen()
        result = run(forge, opener)
        self.assertEqual(result["action"], "stepped-down")
        self.assertEqual(
            [(b, base) for b, base, _ in opener.opened],
            [("platform-agent/revert-7", "main"), ("platform-agent/automerge-step-down-7", "main")],
        )
        comments = [p for v, p in forge.calls if v == "proposal-comment"]
        self.assertEqual(len(comments), 1)
        body = comments[0]["body"]
        self.assertIn(pms.MARKER, body)
        self.assertIn(result["revert"], body)
        self.assertIn(result["stepDown"], body)
        self.assertEqual(body.count("\n"), 2)  # one line, a blank, the marker
        self.assertNotIn("errors", result)
        for verb in ("proposal-update", "proposal-close", "label-ensure"):
            self.assertNotIn(verb, forge.verbs())

    def test_fast_forward_merge_without_a_merge_commit(self):
        # GitLab leaves mergeCommit empty after a fast-forward merge.
        forge, opener = FakeForge(merge_commit=None), FakeOpen()
        result = run(forge, opener)
        self.assertEqual(result["action"], "stepped-down")
        self.assertEqual(len(opener.opened), 2)
        self.assertIn("This undoes its changes.", opener.bodies[0])
        self.assertNotIn("None", opener.bodies[0])

    def test_existing_pull_requests_are_reused(self):
        forge = FakeForge(existing={"platform-agent/revert-7": "R", "platform-agent/automerge-step-down-7": "S"})
        opener = FakeOpen()
        result = run(forge, opener)
        self.assertEqual(opener.opened, [])
        self.assertEqual((result["revert"], result["stepDown"]), ("R", "S"))
        self.assertEqual(forge.verbs().count("proposal-comment"), 1)

    def test_a_refusal_is_said_and_the_other_still_opens(self):
        forge = FakeForge()
        result = run(forge, FakeOpen(fail={"platform-agent/revert-7"}))
        self.assertEqual(result["action"], "stepped-down")
        self.assertNotIn("revert", result)
        self.assertTrue(result["stepDown"])
        self.assertEqual(result["refused"], {"revert": "platform-agent/revert-7 broke"})
        body = next(p for v, p in forge.calls if v == "proposal-comment")["body"]
        self.assertTrue(body.startswith("Still broken after merge, so I opened a pull request to stop"))
        self.assertIn("I did not open a revert: platform-agent/revert-7 broke.", body)

    def test_both_refused_still_comments_once(self):
        forge = FakeForge()
        run(forge, FakeOpen(fail={"platform-agent/revert-7", "platform-agent/automerge-step-down-7"}))
        body = next(p for v, p in forge.calls if v == "proposal-comment")["body"]
        self.assertTrue(body.startswith("Still broken after merge. I did not open a revert"))

    def test_a_revert_the_forge_opened_ready_is_not_reused_as_one_this_opened(self):
        # Attempt one: the broker refuses the revert's create after the forge opened it ready for
        # review, and the comment then fails. Attempt two finds that pull request on the branch.
        class Refused(FakeOpen):
            def __call__(self, forge, repo, branch, *rest):
                if branch == "platform-agent/revert-7":
                    raise pms.DraftRefused("the forge opened the proposal ready for review", opened=True)
                return super().__call__(forge, repo, branch, *rest)

        class NoComment(FakeForge):
            def __call__(self, verb, payload):
                if verb == "proposal-comment":
                    raise RuntimeError("502")
                return super().__call__(verb, payload)

        first = run(NoComment(), Refused())
        self.assertEqual((first["action"], first["draftRefused"]), ("retry", ["revert"]))
        self.assertNotIn("revert", first)

        class Listing(FakeForge):
            def __call__(self, verb, payload):
                if verb == "proposal-list":
                    self.calls.append((verb, payload))
                    found = self.existing.get(payload["source"])
                    return {"proposals": [found] if found else []}
                return super().__call__(verb, payload)

        ready = {"url": "R", "state": "open", "draft": False}
        forge = Listing(existing={"platform-agent/revert-7": ready})
        second = pms.step_down(REPO, 7, "no-pdb", "dev", "still_broken", automerge="on", forge=forge,
                               open_proposal=FakeOpen(), draft_refused=tuple(first["draftRefused"]))
        self.assertEqual(second["action"], "stepped-down")
        self.assertNotIn("revert", second)
        self.assertEqual(second["draftRefused"], ["revert"])
        self.assertIn("not as a draft. It is open at R", second["refused"]["revert"])
        body = next(p for v, p in forge.calls if v == "proposal-comment")["body"]
        self.assertIn("I did not open a revert: KUBEAGENTS_PROPOSAL_DRAFT is on", body)
        self.assertNotIn("I opened a revert", body)

        # Reused as before: without the earlier refusal, once it is a draft, or once it is closed.
        for name, told, found in (("not told", (), ready), ("now a draft", ("revert",), {**ready, "draft": True}),
                                  ("closed", ("revert",), {**ready, "state": "closed"})):
            with self.subTest(name):
                forge = Listing(existing={"platform-agent/revert-7": found})
                result = pms.step_down(REPO, 7, "no-pdb", "dev", "still_broken", automerge="on", forge=forge,
                                       open_proposal=FakeOpen(), draft_refused=told)
                self.assertEqual(result["revert"], "R")
                self.assertNotIn("revert", result.get("refused", {}))

    def test_the_step_down_pull_request_the_forge_opened_ready_is_not_reused_either(self):
        class Listing(FakeForge):
            def __call__(self, verb, payload):
                if verb == "proposal-list":
                    found = self.existing.get(payload["source"])
                    return {"proposals": [found] if found else []}
                return super().__call__(verb, payload)

        forge = Listing(existing={"platform-agent/automerge-step-down-7": {"url": "S", "state": "open", "draft": False}})
        result = pms.step_down(REPO, 7, "no-pdb", "dev", "still_broken", automerge="on", forge=forge,
                               open_proposal=FakeOpen(), draft_refused=("stepDown", "unknown"))
        self.assertNotIn("stepDown", result)
        self.assertEqual(result["draftRefused"], ["stepDown"])
        self.assertIn("It is open at S", result["refused"]["stepDown"])

    def test_the_cli_takes_what_an_earlier_attempt_was_refused(self):
        import io
        from contextlib import redirect_stdout

        with unittest.mock.patch.object(pms, "step_down", return_value={"action": "none"}) as called, \
                redirect_stdout(io.StringIO()):
            pms.main(["--repo", REPO, "--number", "7", "--kind", "no-pdb", "--environment", "dev",
                      "--outcome", "still_broken", "--draft-refused", "revert,stepDown"])
            pms.main(["--repo", REPO, "--number", "7", "--kind", "no-pdb", "--environment", "dev",
                      "--outcome", "still_broken"])
        self.assertEqual([c.kwargs["draft_refused"] for c in called.call_args_list], [("revert", "stepDown"), ("",)])

    def test_a_transient_failure_waits_for_the_next_run(self):
        class Flaky(FakeOpen):
            def __call__(self, forge, repo, branch, *rest):
                if branch == "platform-agent/revert-7":
                    raise OSError("broker did not answer")
                return super().__call__(forge, repo, branch, *rest)

        forge = FakeForge()
        result = run(forge, Flaky())
        self.assertEqual(result["action"], "retry")
        self.assertTrue(result["stepDown"])
        self.assertNotIn("proposal-comment", forge.verbs())


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class Refused(RuntimeError):
    """A refusal as `vcs_client.VcsError` carries it: a code, and a time to try again when one is named."""

    def __init__(self, message, code=None, retry_at=None):
        super().__init__(message)
        self.code, self.retry_at = code, retry_at


class RefusingForge(FakeForge):
    def __init__(self, refuse, **kwargs):
        super().__init__(**kwargs)
        self.refuse = refuse

    def __call__(self, verb, payload):
        refusal = self.refuse.get(payload.get("source") if verb == "proposal-list" else verb)
        if refusal is not None:
            raise refusal
        return super().__call__(verb, payload)


class TestRateLimitRefusal(unittest.TestCase):
    """A run that failed on rate-limit refusals alone says so by the code, with the time when one is named."""

    REVERT, STEP_DOWN = "platform-agent/revert-7", "platform-agent/automerge-step-down-7"

    def test_the_code_is_the_brokers(self):
        import forge_budget

        self.assertEqual(pms.RATE_LIMITED_CODE, forge_budget.RATE_LIMITED_CODE)

    def test_refused_pull_requests_answer_the_code_and_the_latest_time(self):
        forge = RefusingForge({self.REVERT: Refused("wait", "FORGE_RATE_LIMITED", 1_800_000_100),
                               self.STEP_DOWN: Refused("wait", "FORGE_RATE_LIMITED", 1_800_000_900)})
        result = run(forge)
        self.assertEqual((result["action"], result["code"], result["retryAt"]),
                         ("retry", "FORGE_RATE_LIMITED", 1_800_000_900))
        self.assertEqual(result["errors"], ["revert: wait", "step-down: wait"])
        self.assertNotIn("proposal-comment", forge.verbs())

    def test_a_refusal_that_names_no_time_answers_the_code_alone(self):
        for retry_at in (None, True, "1800000100", 1.5):
            with self.subTest(retry_at=retry_at):
                result = run(RefusingForge({self.REVERT: Refused("wait", "FORGE_RATE_LIMITED", retry_at)}),
                             automerge="off")
                self.assertEqual((result["action"], result["code"]), ("retry", "FORGE_RATE_LIMITED"))
                self.assertNotIn("retryAt", result)

    def test_a_refusal_beside_another_failure_is_an_attempt_like_any_other(self):
        forge = RefusingForge({self.REVERT: Refused("wait", "FORGE_RATE_LIMITED", 1_800_000_100),
                               self.STEP_DOWN: Refused("502", "FORGE_UNAVAILABLE")})
        result = run(forge)
        self.assertEqual(result["action"], "retry")
        self.assertNotIn("code", result)
        self.assertNotIn("retryAt", result)

    def test_a_failure_is_not_read_as_a_refusal_by_its_text(self):
        for failure in (RuntimeError("FORGE_RATE_LIMITED: the forge is rate-limiting this install"),
                        Refused("rate limit exceeded", "FORGE_CALL_FAILED", 1_800_000_100),
                        Refused("rate limit exceeded")):
            with self.subTest(failure=failure):
                result = run(RefusingForge({self.REVERT: failure}))
                self.assertEqual(result["action"], "retry")
                self.assertNotIn("code", result)
                self.assertNotIn("retryAt", result)

    def test_a_refused_comment_answers_the_code_and_keeps_what_opened(self):
        forge = RefusingForge({"proposal-comment": Refused("wait", "FORGE_RATE_LIMITED", 1_800_000_100)})
        result = run(forge)
        self.assertEqual((result["action"], result["code"], result["retryAt"]),
                         ("retry", "FORGE_RATE_LIMITED", 1_800_000_100))
        self.assertTrue(result["revert"].startswith("https://"))
        self.assertEqual(result["errors"], ["comment: wait"])

    def test_a_run_that_did_not_fail_answers_no_code(self):
        for forge, opener in ((FakeForge(), FakeOpen()), (FakeForge(), FakeOpen(fail={self.REVERT}))):
            result = run(forge, opener)
            self.assertEqual(result["action"], "stepped-down")
            self.assertNotIn("code", result)

    def test_the_cli_answers_the_code_for_a_refusal_outside_the_pull_requests(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        argv = ["--repo", REPO, "--number", "7", "--kind", "no-pdb", "--environment", "dev", "--outcome", "still_broken"]
        for refusal, fields in ((Refused("wait", "FORGE_RATE_LIMITED", 1_800_000_100),
                                 {"code": "FORGE_RATE_LIMITED", "retryAt": 1_800_000_100}),
                                (Refused("wait", "FORGE_RATE_LIMITED"), {"code": "FORGE_RATE_LIMITED"}),
                                (Refused("identity: 502", "FORGE_UNAVAILABLE", 1_800_000_100), {})):
            out = io.StringIO()
            with self.subTest(fields=fields), mock.patch.object(pms, "step_down", side_effect=refusal), \
                    redirect_stdout(out):
                self.assertEqual(pms.main(argv), 1)
            answer = json.loads(out.getvalue())
            self.assertEqual(answer.pop("action"), "retry")
            answer.pop("reason")
            self.assertEqual(answer, fields)

    def test_the_brokers_refusal_reaches_the_answer_through_the_client(self):
        # The whole path in the sandbox: the broker's 429 body, `vcs_client`'s error, this script's answer.
        import os
        from unittest import mock

        import forge_budget
        import vcs_client

        held = forge_budget.held(1_800_000_100.2)
        body = {"error": str(held), **held.fields}
        refused = vcs_client.credential_proxy_client.WorkspaceRequestError(held.status, body)
        with mock.patch.dict(os.environ, {vcs_client.BROKER_ENDPOINT_VAR: "http://127.0.0.1:1"}), \
                mock.patch.object(vcs_client.credential_proxy_client, "vcs_call", side_effect=refused):
            self.assertEqual(pms.rate_limit_fields([self._raised(pms._forge(REPO))]),
                             {"code": "FORGE_RATE_LIMITED", "retryAt": 1_800_000_101})

    @staticmethod
    def _raised(forge):
        try:
            forge("proposal-view", {"number": 7})
        except Exception as exc:  # noqa: BLE001 -- the refusal is what the test reads
            return exc
        raise AssertionError("the forge call was not refused")


class FakeVcsClient:
    """The two `vcs_client` calls the writers make, against a real local repository."""

    def local_git(self, tree, *args, check=True, text=True):
        return subprocess.run(["git", "-C", str(tree), *args], capture_output=True, text=text, check=check)

    def commit(self, message, paths=(), spec=None, key=None):
        self.committed = (message, list(paths), spec, key)
        tree = self.tree
        if paths:
            _git(tree, "add", "--", *paths)
        else:
            _git(tree, "add", "--update")
        _git(tree, "commit", "-q", "-m", message)


def _repo():
    tree = Path(tempfile.mkdtemp())
    _git(tree, "init", "-q", "-b", "main")
    _git(tree, "config", "user.email", "t@example.com")
    _git(tree, "config", "user.name", "t")
    (tree / ".kube-agents").mkdir()
    (tree / ar.RULES_FILE).write_text(RULES)
    (tree / "app.yaml").write_text("kind: Deployment\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "-m", "base")
    return tree


class TestWriters(unittest.TestCase):
    def setUp(self):
        self.tree = _repo()
        self.vcs = FakeVcsClient()
        self.vcs.tree = self.tree
        self.fix = {"title": "fix", "url": "https://x/pull/7", "mergeCommit": "abc"}

    def _fix_branch(self, commits=1):
        _git(self.tree, "switch", "-q", "-c", "fix")
        for i in range(commits):
            (self.tree / f"pdb-{i}.yaml").write_text("kind: PodDisruptionBudget\n")
            (self.tree / "app.yaml").write_text(f"kind: Deployment\nrev: {i}\n")
            _git(self.tree, "add", "-A")
            _git(self.tree, "commit", "-q", "-m", f"fix {i}")
        _git(self.tree, "switch", "-q", "main")
        return _git(self.tree, "diff", "main...fix") + "\n"

    def _undone(self):
        self.assertFalse((self.tree / "pdb-0.yaml").exists())
        self.assertFalse((self.tree / "pdb-1.yaml").exists())
        self.assertEqual((self.tree / "app.yaml").read_text(), "kind: Deployment\n")

    def test_merge_commit(self):
        diff = self._fix_branch(commits=2)
        _git(self.tree, "merge", "-q", "--no-ff", "-m", "merge fix", "fix")
        pms._revert_writer(self.fix, 7, diff)(self.tree, self.vcs, REPO, "platform-agent/revert-7")
        self._undone()
        self.assertIn("This undoes the changes of https://x/pull/7", _git(self.tree, "log", "-1", "--format=%B"))
        self.assertEqual(self.vcs.committed[2:], (REPO, "platform-agent/revert-7"))

    def test_squash_of_several_commits(self):
        diff = self._fix_branch(commits=2)
        _git(self.tree, "merge", "-q", "--squash", "fix")
        _git(self.tree, "commit", "-q", "-m", "squashed")
        pms._revert_writer(self.fix, 7, diff)(self.tree, self.vcs, REPO, "b")
        self._undone()

    def test_rebase_of_several_commits_is_undone_whole(self):
        diff = self._fix_branch(commits=2)
        _git(self.tree, "merge", "-q", "--ff-only", "fix")
        pms._revert_writer(self.fix, 7, diff)(self.tree, self.vcs, REPO, "b")
        self._undone()

    def test_already_reverted_is_refused(self):
        diff = self._fix_branch(commits=1)
        _git(self.tree, "merge", "-q", "--no-ff", "-m", "merge fix", "fix")
        _git(self.tree, "revert", "--no-edit", "-m", "1", "HEAD")
        with self.assertRaises(pms.StepDownError):
            pms._revert_writer(self.fix, 7, diff)(self.tree, self.vcs, REPO, "b")

    def test_empty_diff_is_refused(self):
        with self.assertRaises(pms.StepDownError):
            pms._revert_writer(self.fix, 7, "  \n")(self.tree, self.vcs, REPO, "b")

    def test_a_forge_note_in_the_diff_is_retried_not_refused(self):
        diff = self._fix_branch(commits=1)
        _git(self.tree, "merge", "-q", "--no-ff", "-m", "merge fix", "fix")
        for text in (diff + "# diff cut short: only the first 1 files are shown\n",
                     "# Bitbucket did not name both commits of this pull request, so no diff is shown\n"):
            with self.subTest(text[-40:]):
                with self.assertRaises(RuntimeError) as caught:
                    pms._revert_writer(self.fix, 7, text)(self.tree, self.vcs, REPO, "b")
                self.assertNotIsInstance(caught.exception, pms.StepDownError)
        self.assertTrue((self.tree / "pdb-0.yaml").exists())

    def test_a_bare_cr_before_a_hash_is_not_a_forge_note(self):
        _git(self.tree, "switch", "-q", "-c", "fix")
        (self.tree / "mac.txt").write_text("old\r# kept\n", newline="")
        _git(self.tree, "add", "-A")
        _git(self.tree, "commit", "-q", "-m", "fix")
        _git(self.tree, "switch", "-q", "main")
        # Read as bytes: text mode would turn the bare `\r` into a newline.
        diff = subprocess.run(["git", "-C", str(self.tree), "diff", "main...fix"],
                              check=True, capture_output=True).stdout.decode()
        self.assertIn("\r# kept", diff)
        _git(self.tree, "merge", "-q", "--no-ff", "-m", "merge fix", "fix")
        pms._revert_writer(self.fix, 7, diff)(self.tree, self.vcs, REPO, "b")
        self.assertFalse((self.tree / "mac.txt").exists())

    def test_step_down_adds_a_deny_rule(self):
        pms._step_down_writer("no-pdb", "dev", "https://x/pull/7")(self.tree, self.vcs, REPO, "b")
        rules = ar.load(self.tree)
        self.assertEqual(rules.status, ar.LOADED)
        self.assertFalse(ar.decide(rules, "no-pdb", "dev").allowed)
        self.assertIn("https://x/pull/7 was still broken", (self.tree / ar.RULES_FILE).read_text())
        self.assertEqual(self.vcs.committed[1], [ar.RULES_FILE])

    def test_step_down_adds_automerge_to_a_bare_file(self):
        # A fix merged under rules since cut back to `version: 1` still steps down.
        (self.tree / ar.RULES_FILE).write_text("version: 1\n")
        _git(self.tree, "add", "-A")
        _git(self.tree, "commit", "-q", "-m", "bare rules")
        pms._step_down_writer("no-pdb", "dev", "https://x/pull/7")(self.tree, self.vcs, REPO, "b")
        rules = ar.load(self.tree)
        self.assertEqual(rules.deny, (ar.Rule("no-pdb", ("dev",)),))

    def test_step_down_keeps_crlf(self):
        (self.tree / ar.RULES_FILE).write_bytes(RULES.replace("\n", "\r\n").encode())
        pms._step_down_writer("no-pdb", "dev", "u")(self.tree, self.vcs, REPO, "b")
        raw = (self.tree / ar.RULES_FILE).read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        self.assertTrue(raw.startswith(RULES.replace("\n", "\r\n").encode()))
        self.assertFalse(ar.decide(ar.load(self.tree), "no-pdb", "dev").allowed)

    def test_step_down_where_the_base_already_denies_is_refused_before_any_commit(self):
        (self.tree / ar.RULES_FILE).write_text("version: 1\nautomerge:\n  deny:\n    - fix: '*'\n      environments: [dev]\n")
        _git(self.tree, "add", "-A")
        _git(self.tree, "commit", "-q", "-m", "deny all in dev")
        with self.assertRaisesRegex(pms.StepDownError, "already denies no-pdb fixes in dev"):
            pms._step_down_writer("no-pdb", "dev", "u")(self.tree, self.vcs, REPO, "b")
        self.assertFalse(hasattr(self.vcs, "committed"))

    def test_step_down_without_a_rules_file_is_refused(self):
        (self.tree / ar.RULES_FILE).unlink()
        with self.assertRaises(pms.StepDownError):
            pms._step_down_writer("no-pdb", "dev", "u")(self.tree, self.vcs, REPO, "b")

    def test_step_down_for_risk_kind_writes_reason_deny_rule(self):
        (self.tree / ar.RULES_FILE).write_text(
            "version: 1\nautomerge:\n  allow:\n    - max_risk: low\n      environments: [dev]\n",
            encoding="utf-8",
        )
        pms._step_down_writer("risk:REPLICA_COUNT_CHANGE", "dev", "https://github.com/acme/fleet/pull/12")(
            self.tree, self.vcs, REPO, "b"
        )
        rules = ar.load(self.tree)
        self.assertEqual(rules.status, ar.LOADED)
        self.assertEqual(len(rules.deny), 1)
        self.assertEqual(rules.deny[0].reason, "REPLICA_COUNT_CHANGE")
        self.assertEqual(rules.deny[0].environments, ("dev",))
        self.assertFalse(ar.decide_risk(rules, "low", "dev", reason_codes=["REPLICA_COUNT_CHANGE"]).allowed)
        self.assertTrue(ar.decide_risk(rules, "low", "dev", reason_codes=["RESOURCE_LIMIT_INCREASE"]).allowed)
        self.assertIn("REPLICA_COUNT_CHANGE", self.vcs.committed[0])

    def test_step_down_for_risk_kind_refuses_duplicate_reason_deny(self):
        (self.tree / ar.RULES_FILE).write_text(
            "version: 1\nautomerge:\n  allow:\n    - max_risk: low\n      environments: [dev]\n"
            "  deny:\n    - reason: REPLICA_COUNT_CHANGE\n      environments: [dev]\n",
            encoding="utf-8",
        )
        with self.assertRaises(pms.StepDownError):
            pms._step_down_writer("risk:REPLICA_COUNT_CHANGE", "dev", "u")(self.tree, self.vcs, REPO, "b")
        self.assertFalse(hasattr(self.vcs, "committed"))


class TestOpen(unittest.TestCase):
    def test_published_branch_without_a_pull_request_is_opened_as_is(self):
        calls = []

        def forge(verb, payload):
            calls.append(verb)
            if verb == "branch-view":
                return {"branch": {"exists": True}}
            return {"proposal": {"url": "P"}}

        fake = types.ModuleType("vcs_client")
        with unittest.mock.patch.dict("sys.modules", {"vcs_client": fake}):
            url = pms._open(forge, REPO, "platform-agent/revert-7", "main", "t", "b", lambda *a: None)
        self.assertEqual(url, "P")
        self.assertEqual(calls, ["branch-view", "proposal-create"])

    def test_draft_reaches_the_forge(self):
        created = []

        def forge(verb, payload):
            if verb == "branch-view":
                return {"branch": {"exists": True}}
            created.append(payload)
            return {"proposal": {"url": "P"}}

        fake = types.ModuleType("vcs_client")
        with unittest.mock.patch.dict("sys.modules", {"vcs_client": fake}):
            pms._open(forge, REPO, "b", "main", "t", "b", lambda *a: None, draft=True)
            pms._open(forge, REPO, "b", "main", "t", "b", lambda *a: None)
        self.assertEqual([c["draft"] for c in created], [True, None])

    def test_a_draft_mode_refusal_of_the_create_is_a_refusal_not_a_retry(self):
        import vcs_broker
        import vcs_client

        self.assertEqual(
            pms.DRAFT_MODE_REFUSAL_CODES, {vcs_broker.DRAFT_NOT_MADE_CODE, vcs_broker.DRAFT_UNSUPPORTED_CODE}
        )
        fake = types.ModuleType("vcs_client")
        for code in (*sorted(pms.DRAFT_MODE_REFUSAL_CODES), "FORGE_REJECTED"):
            def forge(verb, payload, code=code):
                if verb == "branch-view":
                    return {"branch": {"exists": True}}
                raise vcs_client.VcsError("no draft here", code=code)

            raised = vcs_client.VcsError if code == "FORGE_REJECTED" else pms.DraftRefused
            with self.subTest(code=code), unittest.mock.patch.dict("sys.modules", {"vcs_client": fake}):
                with self.assertRaises(raised) as caught:
                    pms._open(forge, REPO, "b", "main", "t", "b", lambda *a: None)
                self.assertIn("no draft here", str(caught.exception))
                if raised is pms.DraftRefused:
                    # Only the one that leaves a pull request open is told to the next attempt.
                    self.assertIsInstance(caught.exception, pms.StepDownError)
                    self.assertEqual(caught.exception.opened, code == vcs_broker.DRAFT_NOT_MADE_CODE)


if __name__ == "__main__":
    unittest.main()
