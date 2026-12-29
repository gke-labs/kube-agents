"""Tests for slack_moments, the opened-PR and needs-you layout."""

import ast
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import slack_moments as m
import slack_presenter as p

PR = "https://github.com/acme/fleet-config/pull/412"


def _buttons(blocks):
    return [e for b in blocks if b["type"] == "actions" for e in b["elements"]]


def _contexts(blocks):
    return [b["elements"][0]["text"] for b in blocks if b["type"] == "context"]


class StandaloneTest(unittest.TestCase):
    def test_imports_nothing_from_the_gateway_or_slack(self):
        tree = ast.parse(Path(m.__file__).read_text())
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        self.assertEqual(roots - {"__future__", "re", "unicodedata", "collections", "slack_presenter"}, set())


class OpenedPrTest(unittest.TestCase):
    def test_finds_a_pr_on_a_line_that_says_it_was_opened(self):
        text = f"Checked the limits.\nOpened {PR}/files for review."
        self.assertEqual(m.opened_pr(text), (PR, "fleet-config", "412", f"Opened {PR}/files for review."))

    def test_each_verb_counts_and_case_does_not(self):
        for verb in ("opened", "Created", "RAISED", "filed", "submitted"):
            self.assertIsNotNone(m.opened_pr(f"{verb} {PR}"), verb)

    def test_a_cited_pr_is_not_announced(self):
        self.assertIsNone(m.opened_pr(f"{PR} already covers this"))
        self.assertIsNone(m.opened_pr(f"See {PR}; reopening is not needed"))

    def test_the_verb_must_be_on_the_line_with_the_url(self):
        self.assertIsNone(m.opened_pr(f"Opened the file.\n{PR}"))

    def test_the_verb_must_come_before_the_url(self):
        self.assertIsNone(m.opened_pr(f"regression came from {PR}, opened by bob last week"))
        self.assertIsNone(m.opened_pr(f"Opened the runbook; {PR} explains it"))

    def test_a_pr_or_pull_request_between_the_verb_and_the_url(self):
        for lead in ("Opened PR", "created a pull request:", "Raised a new PR", "filed the PR"):
            self.assertEqual(m.opened_pr(f"{lead} {PR}")[0], PR, lead)
        self.assertEqual(m.opened_pr(f"Opened <{PR}|PR #412>")[0], PR)
        self.assertEqual(m.opened_pr(f"Opened [PR #412]({PR})")[0], PR)
        self.assertEqual(m.opened_pr(f"Opened PR #412: {PR}")[0], PR)
        for lead in ("I opened PR #412 (", "Opened PR #412 — ", "Opened PR #412 - ", "Opened pull request #412 ("):
            self.assertEqual(m.opened_pr(f"{lead}{PR}) to raise the limit")[0], PR, lead)

    def test_a_negated_verb_is_not_an_opened_pr(self):
        for lead in ("I have not opened", "Never opened", "I haven't yet opened a PR:", "didn't create"):
            self.assertIsNone(m.opened_pr(f"{lead} {PR}"), lead)
        # A join word after the negation reads as our own step, so only NEGATED_VERB refuses these.
        for lead in (
            "I have not and opened", "I have not tested and opened", "I never tested and opened",
            "I haven't tested and opened", "I didn't rebase and opened",
        ):
            self.assertIsNone(m.opened_pr(f"{lead} {PR}"), lead)

    def test_someone_else_as_the_subject_is_not_ours(self):
        for lead in (
            "Dependabot opened", "alice created", "bob has opened", "Renovate just opened",
            "Dependabot then opened", "Alice reviewed and opened", "@bob and opened", "bob successfully opened",
            "bob reviewed and opened", "Kube Agents Robot then opened", "Fred reviewed and opened",
            "Tests passed. Renovate rebased and opened", "the bot then opened",
            "dependabot[bot] opened", "renovate[bot] just opened", "Kelly opened", "Emily created",
            "Kelly reviewed and opened", "`dependabot[bot]` opened", "**Dependabot** opened",
            "Renovate (bot) opened", "<@U123> opened", "_renovate_ opened", "Ahmed then opened",
            "Fred then opened", "Mohammed and opened", "Ted and then opened", "Done. Dependabot opened",
            "Fred reviewed it, and opened",
        ):
            self.assertIsNone(m.opened_pr(f"{lead} {PR} to bump the base image"), lead)

    def test_our_own_subject_or_steps_still_count(self):
        for lead in (
            "I opened", "We've opened", "I have just opened", "Re-ran the suite and opened PR", "- Opened",
            "✅ Opened", "Done: opened", "Successfully created PR #412:", "Successfully opened",
            "I have successfully opened", "Finally opened", "Done! I’ve opened", "I have now also opened",
            "Fixed and opened", "Checked the limits, then opened", "I reviewed and opened",
            "Just fixed it and then opened", "Tests passed. Rebuilt the image and opened", "We've tested and opened",
            "Bumped the image tag in `values.yaml` and opened", "Superseded https://github.com/acme/x/pull/300 and opened",
            "Bumped the chart to 1.4.2 and opened", "Fixed main.py:42 and then opened", "I then opened",
            "Then I opened", "**Done:** opened", "Checked it: opened",
        ):
            self.assertEqual(m.opened_pr(f"{lead} {PR}")[0], PR, lead)

    def test_i_or_we_after_a_leading_clause_is_ours(self):
        for lead in (
            "Tests pass, so I opened", "Once CI was green I opened", "Done — I opened",
            "Dependabot's PR was stale and I opened", "Fix verified - I've opened", "It built, and we have opened",
        ):
            self.assertEqual(m.opened_pr(f"{lead} {PR}")[0], PR, lead)

    def test_a_label_before_the_url_is_an_opened_pr(self):
        for line in (
            f"Opened: {PR}", f"Opened: <{PR}>", f"PR opened: {PR}", f"**Opened PR:** <{PR}>",
            f"*Opened PR* {PR}", f"**Opened:** [PR #412]({PR})", f"`Created` {PR}",
        ):
            self.assertEqual(m.opened_pr(line)[0], PR, line)
        self.assertIsNone(m.opened_pr(f"Bob's PR opened: {PR}"))

    def test_a_labels_evidence_keeps_its_markup_and_drops_the_url(self):
        blocks, _ = m.pr_opened(*m.opened_pr(f"**Opened PR:** <{PR}>"))
        self.assertEqual(_contexts(blocks)[0], "*Opened PR #412*")

    def test_markup_wrapped_round_the_url_goes_with_it(self):
        for line in (f"Opened PR **{PR}**", f"Opened PR **<{PR}>**", f"Opened PR `{PR}`", f"Opened `{PR}`"):
            blocks, _ = m.pr_opened(*m.opened_pr(line))
            self.assertEqual(_contexts(blocks)[0], "Opened PR #412", line)
        blocks, _ = m.pr_opened(*m.opened_pr(f"**Done, opened PR {PR}**"))
        self.assertEqual(_contexts(blocks)[0], "*Done, opened PR #412*")

    def test_every_opened_pr_in_a_text_is_found(self):
        other = "https://github.com/acme/other/pull/7"
        found = list(m.opened_prs(f"- Opened {PR}\n- Opened {other}, and opened {PR}/files"))
        self.assertEqual([f[0] for f in found], [PR, other, PR])
        self.assertEqual(list(m.opened_prs(f"{PR} already covers it")), [])

    def test_another_link_on_the_pr_line_stays_text(self):
        blocks, _ = m.pr_opened(*m.opened_pr(f"Opened PR {PR}, see [docs](https://other.example/x)"))
        self.assertEqual(_contexts(blocks)[0], "Opened PR #412, see [docs](https://other.example/x)")

    def test_a_draft_pr_is_an_opened_pr(self):
        for line in (f"Opened a draft PR {PR}", f"Opened a new draft PR: {PR}"):
            self.assertIsNotNone(m.opened_pr(line), line)

    def test_words_between_pr_and_the_url_in_one_sentence_still_count(self):
        for lead in (
            "Opened PR #412 in acme/x:",
            "Opened PR #412 for the memory limit:",
            "Opened PR #412 against main:",
            "Opened a new draft PR for the limit:",
        ):
            self.assertEqual(m.opened_pr(f"{lead} {PR}")[0], PR, lead)
        self.assertIsNone(m.opened_pr(f"Bob opened PR #412 against main: {PR}"))
        self.assertIsNone(m.opened_pr(f"Opened PR #412 against main. The fix is {PR}"))

    def test_a_pr_the_sentence_only_cites_is_not_the_opened_one(self):
        for line in (
            f"Opened PR #500, which reverts {PR}",
            f"Opened a PR to supersede {PR}",
            f"Opened PR #500 as a follow-up to {PR}",
            f"Opened PR #500 in acme/x: {PR}",
        ):
            self.assertIsNone(m.opened_pr(line), line)

    def test_a_name_before_a_colon_or_comma_is_someone_else(self):
        self.assertIsNone(m.opened_pr(f"Dependabot: opened {PR}"))
        self.assertIsNone(m.opened_pr(f"Renovate, as usual, opened {PR}"))
        for lead in ("We, as usual, opened", "✅, opened", "✅: opened"):
            self.assertEqual(m.opened_pr(f"{lead} {PR}")[0], PR, lead)

    def test_another_subject_after_our_first_step_is_not_ours(self):
        for lead in (
            "Checked with Bob and he then opened", "Confirmed with Alice, who then opened",
            "Reviewed Alice's branch, which she then opened", "Asked the team and they opened",
            "Ran the bot, which then opened",
        ):
            self.assertIsNone(m.opened_pr(f"{lead} {PR}"), lead)

    def test_a_long_line_is_clipped_under_the_headline(self):
        line = f"Opened {PR} " + "because " * 1000
        blocks, _ = m.pr_opened(*m.opened_pr(line))
        self.assertLessEqual(len(_contexts(blocks)[0]), m.EVIDENCE_MAX)
        self.assertTrue(_contexts(blocks)[0].endswith(p.ELLIPSIS))

    def test_a_name_ending_in_ed_is_someone_else(self):
        for line in (
            f"Fred: opened {PR}", f"Mohammed, as usual, opened {PR}", f"Triggered by Renovate, opened {PR}",
            f"Triggered by Renovate and opened {PR}", f"Rotated by cert-manager: opened {PR}",
        ):
            self.assertIsNone(m.opened_pr(line), line)

    def test_our_own_outcome_and_step_labels_still_open_a_pr(self):
        for line in (
            f"Resolved: opened {PR}", f"Tests passed, opened {PR}", f"Working on it, opened {PR}",
            f"Addressed the review, opened {PR}", f"Drained node-a and opened {PR}", f"Rotated the cert, opened {PR}",
            f"Cordoned node-b: opened {PR}", f"Fixed by bumping the chart, opened {PR}",
            f"Fixed by hand, opened {PR}", f"Scaled by 2x and opened {PR}",
        ):
            self.assertEqual(m.opened_pr(line)[0], PR, line)

    def test_the_opened_pr_is_found_after_a_cited_one(self):
        other = "https://github.com/acme/x/pull/300"
        self.assertEqual(m.opened_pr(f"Following up {other}, opened {PR}")[0], PR)

    def test_an_issue_url_is_not_a_pr(self):
        self.assertIsNone(m.opened_pr("Opened https://github.com/acme/fleet-config/issues/9"))

    def test_a_pr_off_github_or_over_http_is_not_announced(self):
        for url in (
            "http://evil.example/acme/payments/pull/42", "https://evil.example/acme/payments/pull/42",
            "http://github.com/acme/payments/pull/42", "https://github.com.evil.example/acme/payments/pull/42",
            "https://evilgithub.com/acme/payments/pull/42",
        ):
            self.assertIsNone(m.opened_pr(f"Opened {url} to fix the probe."), url)

    def test_empty_and_none(self):
        self.assertIsNone(m.opened_pr(""))
        self.assertIsNone(m.opened_pr(None))


class PrOpenedTest(unittest.TestCase):
    def test_headline_evidence_and_two_url_buttons(self):
        blocks, text = m.pr_opened(PR, "fleet-config", "412", f"Opened PR {PR} raising the limit")
        self.assertEqual(blocks[0]["text"]["text"], "*I opened PR #412 in fleet-config. It's yours to review.*")
        self.assertEqual(_contexts(blocks), ["Opened PR #412 raising the limit"])
        buttons = _buttons(blocks)
        self.assertEqual([b["text"]["text"] for b in buttons], ["Open PR ↗", "Files changed ↗"])
        self.assertEqual([b["url"] for b in buttons], [PR, PR + "/files"])
        self.assertTrue(all(p.LINK_ACTION_ID_PATTERN.search(b["action_id"]) for b in buttons))
        self.assertTrue(all(b["action_id"].startswith("kage_pr.") for b in buttons))
        self.assertEqual(text.split("\n")[1], "Opened PR #412 raising the limit")
        self.assertIn(PR + "/files", text)

    def test_a_link_around_the_url_is_shortened_whole(self):
        for line in (f"Opened <{PR}|PR #412> raising it", f"Opened [PR #412]({PR}) raising it"):
            blocks, _ = m.pr_opened(PR, "fleet-config", "412", line)
            self.assertEqual(_contexts(blocks), ["Opened PR #412 raising it"], line)

    def test_a_tail_after_the_number_goes_with_the_url(self):
        for tail in ("/files", "?diff=split", "#discussion_r1", "/files#diff-1"):
            blocks, _ = m.pr_opened(PR, "fleet-config", "412", f"Opened {PR}{tail} for review.")
            self.assertEqual(_contexts(blocks), ["Opened PR #412 for review."], tail)
        blocks, _ = m.pr_opened(PR, "fleet-config", "412", f"Opened [PR #412]({PR}/files) for review.")
        self.assertEqual(_contexts(blocks), ["Opened PR #412 for review."])

    def test_a_number_before_the_url_is_not_repeated(self):
        for line in (f"I opened PR #412 ({PR}) to raise it", f"I opened PR #412 — {PR} to raise it",
                     f"I opened PR #412: {PR} to raise it"):
            blocks, _ = m.pr_opened(PR, "fleet-config", "412", line)
            self.assertEqual(_contexts(blocks), ["I opened PR #412 to raise it"], line)

    def test_the_workers_line_cannot_mention_anyone(self):
        blocks, text = m.pr_opened(PR, "fleet-config", "412", f"Opened {PR} <!channel>")
        self.assertEqual(_contexts(blocks), ["Opened PR #412 &lt;!channel&gt;"])
        self.assertNotIn("<!channel>", text)

    def test_a_draft_says_so_and_a_merged_one_says_it_merged(self):
        blocks, text = m.pr_opened(PR, "fleet-config", "412", f"Opened PR {PR}", draft=True)
        headline = "*I opened draft PR #412 in fleet-config. It's yours to review and mark ready.*"
        self.assertEqual(blocks[0]["text"]["text"], headline)
        self.assertEqual(text.split("\n")[0], headline)
        mr_blocks, _ = m.pr_opened(MR, "infra", "12", f"Opened MR {MR}", state="open", draft=True)
        self.assertEqual(
            mr_blocks[0]["text"]["text"],
            "*I opened draft merge request !12 in infra. It's yours to review and mark ready.*",
        )
        self.assertEqual(
            m.pr_headline(PR, "fleet-config", "412", state="merged", draft=True),
            "I opened PR #412 in fleet-config and it auto-merged.",
        )
        for not_true in (False, None, "true", 1):
            with self.subTest(draft=not_true):
                self.assertEqual(
                    m.pr_headline(PR, "fleet-config", "412", draft=not_true),
                    "I opened PR #412 in fleet-config. It's yours to review.",
                )

    def test_merged_state_uses_auto_merged_headline_and_open_or_missing_asks_for_review(self):
        for state in ("merged", " MERGED "):
            with self.subTest(state=state):
                blocks, text = m.pr_opened(PR, "fleet-config", "412", f"Opened PR {PR}", state=state)
                self.assertEqual(blocks[0]["text"]["text"], "*I opened PR #412 in fleet-config and it auto-merged.*")
                self.assertEqual(text.split("\n")[0], "*I opened PR #412 in fleet-config and it auto-merged.*")
                self.assertNotIn("yours to review", text)

        mr_blocks, mr_text = m.pr_opened(MR, "infra", "12", f"Opened MR {MR}", state="merged")
        self.assertEqual(mr_blocks[0]["text"]["text"], "*I opened merge request !12 in infra and it auto-merged.*")
        self.assertEqual(mr_text.split("\n")[0], "*I opened merge request !12 in infra and it auto-merged.*")

        for state in ("open", "", None):
            with self.subTest(state=state):
                open_blocks, open_text = m.pr_opened(PR, "fleet-config", "412", f"Opened PR {PR}", state=state)
                self.assertEqual(
                    open_blocks[0]["text"]["text"],
                    "*I opened PR #412 in fleet-config. It's yours to review.*",
                )
                self.assertEqual(
                    open_text.split("\n")[0],
                    "*I opened PR #412 in fleet-config. It's yours to review.*",
                )


class ProposalEventTest(unittest.TestCase):
    """:func:`m.proposal_ref` and :func:`m.evidence_line`, which the ``pr_opened`` event path reads."""

    PR9 = "https://github.com/acme/fleet/pull/9"

    def test_proposal_ref_reads_a_github_pr_and_a_managed_merge_request(self):
        self.assertEqual(m.proposal_ref(PR + "/files"), (PR, "fleet-config", "412"))
        self.assertEqual(m.proposal_ref(MR), (MR, "infra", "12"))
        self.assertIsNone(m.proposal_ref(SELF_MANAGED_MR))
        self.assertEqual(m.proposal_ref(SELF_MANAGED_MR, {"gitlab.example.com"}), (SELF_MANAGED_MR, "infra", "7"))
        for url in ("https://github.example.com/acme/fleet/pull/3", "https://github.com/acme/fleet/issues/3", ""):
            self.assertIsNone(m.proposal_ref(url), url)
        ghe = "https://github.example.com/acme/fleet/pull/3"
        self.assertEqual(m.proposal_ref(ghe, github_host="github.example.com"), (ghe, "fleet", "3"))

    def test_evidence_is_the_first_line_naming_the_pr_by_url_or_number(self):
        text = "Checked seeded-a.\nBoth fixes are up for review in PR #9\nDone."
        self.assertEqual(m.evidence_line(text, self.PR9, "9"), "Both fixes are up for review in PR #9")
        self.assertEqual(m.evidence_line(f"Review it at {self.PR9}/files", self.PR9, "9"), f"Review it at {self.PR9}/files")
        self.assertEqual(m.evidence_line("Waiting on review of MR !12.", MR, "12"), "Waiting on review of MR !12.")
        self.assertEqual(m.evidence_line("Checked seeded-a.", self.PR9, "9"), "")

    def test_another_pr_whose_number_extends_this_ones_is_not_its_evidence(self):
        line = "Rebased on https://github.com/acme/fleet/pull/91, which bob opened; see #91 and #900."
        self.assertEqual(m.evidence_line(line, self.PR9, "9"), "")

    def test_the_url_of_another_pr_is_not_folded_into_this_ones_reference(self):
        line = f"Opened {self.PR9}, after https://github.com/acme/fleet/pull/91."
        blocks, _ = m.pr_opened(self.PR9, "fleet", "9", line)
        self.assertEqual(_contexts(blocks), ["Opened PR #9, after https://github.com/acme/fleet/pull/91."])


BITBUCKET_PR = "https://bitbucket.org/acme/infra/pull-requests/12"


class BitbucketPullRequestTest(unittest.TestCase):
    def test_proposal_ref_reads_a_bitbucket_cloud_pull_request(self):
        self.assertEqual(m.proposal_ref(BITBUCKET_PR), (BITBUCKET_PR, "infra", "12"))
        for tail in ("/diff", "#comment-1", "/_/diff#comment-42"):
            self.assertEqual(m.proposal_ref(BITBUCKET_PR + tail), (BITBUCKET_PR, "infra", "12"), tail)

    def test_a_lookalike_host_another_host_or_plain_http_is_not_announced(self):
        for url in (
            "https://bitbucket.org.evil.example/acme/infra/pull-requests/1",
            "https://evilbitbucket.org/acme/infra/pull-requests/1",
            "https://user@bitbucket.org/acme/infra/pull-requests/1",
            "http://bitbucket.org/acme/infra/pull-requests/1",
            "https://bitbucket.example.com/projects/ACME/repos/infra/pull-requests/1",
            "https://bitbucket.org/acme/infra/issues/1",
            "https://bitbucket.org/acme/pull-requests/1",
            "https://bitbucket.org/acme/infra?next=/pull-requests/12",
            "https://bitbucket.org/acme/infra#section/pull-requests/12",
        ):
            self.assertIsNone(m.proposal_ref(url), url)
            self.assertIsNone(m.opened_pr(f"Opened {url}"), url)

    def test_the_prose_fallback_finds_one_the_worker_opened(self):
        text = f"Checked the limits.\nOpened PR #12: {BITBUCKET_PR}/diff for review."
        self.assertEqual(m.opened_pr(text), (BITBUCKET_PR, "infra", "12", f"Opened PR #12: {BITBUCKET_PR}/diff for review."))
        self.assertIsNone(m.opened_pr(f"Renovate opened {BITBUCKET_PR}"))
        self.assertIsNone(m.opened_pr(f"Opened MR {BITBUCKET_PR}"))
        found = list(m.opened_prs(f"- Opened {BITBUCKET_PR} and opened {PR}"))
        self.assertEqual([f[0] for f in found], [BITBUCKET_PR, PR])

    def test_headline_evidence_and_two_url_buttons(self):
        blocks, text = m.pr_opened(BITBUCKET_PR, "infra", "12", f"Opened PR #12: {BITBUCKET_PR}/diff raising the limit")
        self.assertEqual(blocks[0]["text"]["text"], "*I opened PR #12 in infra. It's yours to review.*")
        self.assertEqual(_contexts(blocks), ["Opened PR #12 raising the limit"])
        buttons = _buttons(blocks)
        self.assertEqual([b["text"]["text"] for b in buttons], ["Open PR ↗", "Files changed ↗"])
        self.assertEqual([b["url"] for b in buttons], [BITBUCKET_PR, BITBUCKET_PR + "/diff"])
        self.assertEqual(text.split("\n")[1], "Opened PR #12 raising the limit")


MR = "https://gitlab.com/acme/platform/infra/-/merge_requests/12"
SELF_MANAGED_MR = "https://gitlab.example.com/acme/infra/-/merge_requests/7"


class OpenedMergeRequestTest(unittest.TestCase):
    def test_finds_a_gitlab_com_merge_request_with_subgroups(self):
        text = f"Checked the limits.\nOpened {MR} for review."
        self.assertEqual(m.opened_pr(text), (MR, "infra", "12", f"Opened {MR} for review."))

    def test_a_tail_after_the_number_is_left_out_of_the_url(self):
        for tail in ("/diffs", "#note_1", "/diffs?view=parallel"):
            self.assertEqual(m.opened_pr(f"Opened {MR}{tail}")[:3], (MR, "infra", "12"), tail)

    def test_mr_or_merge_request_between_the_verb_and_the_url(self):
        for line in (
            f"Opened MR !12: {MR}", f"Opened merge request {MR}", f"Created a new MR {MR}",
            f"Opened MR !12 in platform/infra: {MR}", f"MR opened: {MR}", f"Opened [MR !12]({MR})",
        ):
            self.assertEqual(m.opened_pr(line)[0], MR, line)

    def test_another_merge_request_number_or_a_pr_noun_is_not_this_one(self):
        self.assertIsNone(m.opened_pr(f"Opened MR !13 in platform/infra: {MR}"))
        self.assertIsNone(m.opened_pr(f"Opened PR {MR}"))
        self.assertIsNone(m.opened_pr(f"Opened MR {PR}"))

    def test_a_negated_verb_is_not_an_opened_merge_request(self):
        for lead in ("I have not opened", "Never opened", "I haven't yet opened an MR:", "didn't create"):
            self.assertIsNone(m.opened_pr(f"{lead} {MR}"), lead)
        # A join word after the negation reads as our own step, so only NEGATED_VERB refuses these.
        for lead in (
            "I have not and opened", "I have not tested and opened", "I never tested and opened",
            "I haven't tested and opened", "I didn't rebase and opened",
        ):
            self.assertIsNone(m.opened_pr(f"{lead} {MR}"), lead)

    def test_someone_else_as_the_subject_is_not_ours(self):
        for line in (
            f"Renovate opened {MR}", f"Dependabot: opened {MR}", f"regression came from {MR}, opened by bob",
            f"Checked with Bob and he then opened {MR}", f"Bob's MR opened: {MR}",
        ):
            self.assertIsNone(m.opened_pr(line), line)

    def test_a_self_managed_host_counts_only_when_the_caller_names_it(self):
        line = f"Opened {SELF_MANAGED_MR}"
        self.assertIsNone(m.opened_pr(line))
        self.assertIsNone(m.opened_pr(line, {"gitlab.other.example"}))
        self.assertEqual(m.opened_pr(line, {"gitlab.example.com"})[:3], (SELF_MANAGED_MR, "infra", "7"))
        self.assertEqual(m.opened_pr(line, {"GitLab.Example.com"})[0], SELF_MANAGED_MR)
        with_port = "https://gitlab.example.com:8443/acme/infra/-/merge_requests/3"
        self.assertEqual(m.opened_pr(f"Opened {with_port}", {"gitlab.example.com"})[:3], (with_port, "infra", "3"))

    def test_a_lookalike_host_or_plain_http_is_not_announced(self):
        for url in (
            "https://gitlab.com.evil.example/acme/infra/-/merge_requests/1",
            "https://evilgitlab.com/acme/infra/-/merge_requests/1",
            "https://user@gitlab.com/acme/infra/-/merge_requests/1",
            "http://gitlab.com/acme/infra/-/merge_requests/1",
            "https://gitlab.com/acme/-/merge_requests/1",
        ):
            self.assertIsNone(m.opened_pr(f"Opened {url}", {"gitlab.example.com"}), url)

    def test_prs_and_merge_requests_are_found_in_order(self):
        found = list(m.opened_prs(f"- Opened {MR} and opened {PR}\n- Opened {PR}"))
        self.assertEqual([f[0] for f in found], [MR, PR, PR])


class MergeRequestOpenedTest(unittest.TestCase):
    def test_headline_evidence_and_two_url_buttons(self):
        blocks, text = m.pr_opened(MR, "infra", "12", f"Opened MR !12: {MR}/diffs raising the limit")
        self.assertEqual(
            blocks[0]["text"]["text"], "*I opened merge request !12 in infra. It's yours to review.*"
        )
        self.assertEqual(_contexts(blocks), ["Opened MR !12 raising the limit"])
        buttons = _buttons(blocks)
        self.assertEqual([b["text"]["text"] for b in buttons], ["Open MR ↗", "Files changed ↗"])
        self.assertEqual([b["url"] for b in buttons], [MR, MR + "/diffs"])
        self.assertEqual(text.split("\n")[1], "Opened MR !12 raising the limit")

    def test_merge_request_and_its_number_before_the_url_are_not_repeated(self):
        for line in (f"Opened merge request {MR}", f"Opened merge request !12: {MR}", f"Opened MR ({MR})", f"Opened {MR}"):
            blocks, _ = m.pr_opened(MR, "infra", "12", line)
            self.assertEqual(_contexts(blocks), ["Opened MR !12"], line)
        for line, shown in (
            (f"I opened a merge request: {MR}", "I opened an MR !12"),
            (f"A merge request !12: {MR}", "An MR !12"),
            (f"Opened a new merge request {MR}", "Opened a new MR !12"),
            (f"Opened an MR {MR}", "Opened an MR !12"),
        ):
            blocks, _ = m.pr_opened(MR, "infra", "12", line)
            self.assertEqual(_contexts(blocks), [shown], line)


class NeedsYouTest(unittest.TestCase):
    def test_listed_options_become_choice_buttons(self):
        reason = "Which checkout-gateway did you mean?\nTwo clusters run one. Which?\n- seeded-reliability\n2) seeded-debug"
        blocks, text = m.needs_you(reason)
        self.assertEqual(blocks[0]["text"]["text"], "*Which checkout-gateway did you mean?*")
        self.assertEqual(_contexts(blocks), ["Two clusters run one. Which?", m.WAITING])
        buttons = _buttons(blocks)
        self.assertEqual([b["text"]["text"] for b in buttons], ["seeded-reliability", "seeded-debug"])
        self.assertTrue(all(p.CHOICE_ACTION_ID_PATTERN.search(b["action_id"]) for b in buttons))
        self.assertEqual(blocks[-1]["block_id"], p.WAITING_BLOCK_ID)
        self.assertEqual(text.split("\n")[:2], ["*Which checkout-gateway did you mean?*", "Two clusters run one. Which?"])
        self.assertIn("seeded-debug", text)

    def test_option_markup_is_not_on_the_button(self):
        blocks, _ = m.needs_you("Which cluster?\n- `seeded-reliability`\n- **seeded-debug**")
        self.assertEqual([b["text"]["text"] for b in _buttons(blocks)], ["seeded-reliability", "seeded-debug"])

    def test_a_linked_option_is_its_label_on_the_button(self):
        long = "https://github.com/kubernetes-sigs/cluster-api-provider-gcp/pull/1234"
        blocks, _ = m.needs_you(f"Which PR should I merge first?\n- [#412](https://github.com/acme/x/pull/412)\n- [#1234]({long})")
        self.assertEqual([(b["text"]["text"], b["value"]) for b in _buttons(blocks)], [("#412", "#412"), ("#1234", "#1234")])
        self.assertEqual(_contexts(blocks)[0], f"- <https://github.com/acme/x/pull/412|#412>\n- <{long}|#1234>")

    def test_options_without_a_link_are_not_repeated_in_the_detail(self):
        blocks, _ = m.needs_you("Which cluster?\n- seeded-a\n- seeded-b")
        self.assertEqual(_contexts(blocks), [m.WAITING])

    def test_a_glob_or_dunder_option_keeps_its_characters(self):
        blocks, _ = m.needs_you("Which pods?\n- Delete app=web-*\n- Keep `__pycache__`\n- Scale to 2*3")
        self.assertEqual([b["text"]["text"] for b in _buttons(blocks)], ["Delete app=web-*", "Keep __pycache__", "Scale to 2*3"])

    def test_a_glob_or_dunder_headline_keeps_its_characters(self):
        for reason, title in (
            ("Scale app=web-* to 0?\n- Yes\n- No", "Scale app=web-* to 0?"),
            ("Delete __pycache__ from the image?\n- Yes\n- No", "Delete __pycache__ from the image?"),
            ("Delete `app=web-*` & **all** its pods?", "Delete app=web-* & all its pods?"),
        ):
            blocks, text = m.needs_you(reason)
            self.assertEqual(blocks[0]["text"], {"type": "plain_text", "text": title, "emoji": True}, reason)
            self.assertEqual(text.split("\n")[0], title.replace("&", "&amp;"), reason)
            self.assertEqual(m.needs_you_settled(blocks)[0], blocks[0])

    def test_a_headline_the_presenter_keeps_whole_stays_bold(self):
        blocks, text = m.needs_you("Restart the **prod** pods in `web`?\n- Yes\n- No")
        self.assertEqual(blocks[0]["text"], {"type": "mrkdwn", "text": "*Restart the prod pods in web?*"})
        self.assertEqual(text.split("\n")[0], "*Restart the prod pods in web?*")

    def test_a_marker_inside_a_word_keeps_the_headline_bold(self):
        # Slack reads neither as markup, and the fallback keeps both bold too.
        for reason, title in (("Which node_pool should I drain?", "Which node_pool should I drain?"), ("Scale to 2*3 replicas?", "Scale to 2*3 replicas?")):
            blocks, text = m.needs_you(reason + "\n- Yes\n- No")
            self.assertEqual(blocks[0]["text"], {"type": "mrkdwn", "text": f"*{title}*"}, reason)
            self.assertEqual(text.split("\n")[0], f"*{title}*", reason)

    def test_a_list_after_the_question_is_not_choices(self):
        reason = "Should I restart it?\nI found:\n- pod a is OOMKilled\n- pod b is Pending"
        blocks, _ = m.needs_you(reason)
        self.assertEqual(_buttons(blocks), [])
        self.assertEqual(_contexts(blocks)[0], "I found:\n- pod a is OOMKilled\n- pod b is Pending")

    def test_a_plan_after_a_proceed_question_is_not_choices(self):
        for question in (
            "Shall I proceed?", "OK to go ahead?", "Should I continue?", "Do you approve?", "Sound good?",
            "Does this plan look right?", "Does the fix look good to you?", "Does the new plan look right?", "Do these look right?", "Looks OK?", "OK?", "Any objections?",
        ):
            reason = f"Here is the fix. {question}\n1. Drain node-pool-a\n2. Upgrade to 1.31\n3. Uncordon"
            blocks, text = m.needs_you(reason)
            self.assertEqual(_buttons(blocks), [], question)
            self.assertIn("1. Drain node-pool-a", text, question)
        for question in ("Looks good, what next?", "Looks OK, but where should I start?", "Thoughts?"):
            blocks, _ = m.needs_you(f"{question}\n- Drain\n- Upgrade")
            self.assertEqual(len(_buttons(blocks)), 2, question)
        blocks, _ = m.needs_you("Which step should I proceed with?\n- Drain\n- Upgrade")
        self.assertEqual([b["text"]["text"] for b in _buttons(blocks)], ["Drain", "Upgrade"])

    def test_a_question_asking_which_way_to_go_on_keeps_its_buttons(self):
        for question in (
            "How would you like to proceed?",
            "How should we continue?",
            "Can you approve one of these fixes?",
            "Should I proceed with a rollback or a scale-up?",
            "Which fix should I go ahead with?",
        ):
            blocks, _ = m.needs_you(f"The rollout stalled. {question}\n- Roll back\n- Scale up")
            self.assertEqual([b["text"]["text"] for b in _buttons(blocks)], ["Roll back", "Scale up"], question)

    def test_an_emphasised_question_or_a_lettered_list_keeps_its_buttons(self):
        for reason in (
            "**Which cluster should I drain?**\n- seeded-a\n- seeded-b",
            "*Which cluster should I drain?*\n- seeded-a\n- seeded-b",
            "Which cluster should I drain?\nA) seeded-a\nB) seeded-b",
            "Which cluster should I drain?\na. seeded-a\nb. seeded-b",
        ):
            blocks, _ = m.needs_you(reason)
            self.assertEqual([b["text"]["text"] for b in _buttons(blocks)], ["seeded-a", "seeded-b"], reason)

    def test_a_list_that_does_not_end_the_reason_is_not_choices(self):
        blocks, _ = m.needs_you("Which cluster?\n- seeded-a\n- seeded-b\nThe preflight failed on both.")
        self.assertEqual(_buttons(blocks), [])

    def test_the_question_can_follow_the_headline(self):
        blocks, _ = m.needs_you("Preflight failed.\nDetails here.\nWhich should I use?\n\n- seeded-a\n- seeded-b")
        self.assertEqual([b["text"]["text"] for b in _buttons(blocks)], ["seeded-a", "seeded-b"])
        self.assertEqual(_contexts(blocks)[0], "Details here.\nWhich should I use?")

    def test_no_list_is_text_only(self):
        blocks, text = m.needs_you("Which namespace should I scale?")
        self.assertEqual(_buttons(blocks), [])
        self.assertEqual(_contexts(blocks), [m.WAITING])
        self.assertEqual(text, "*Which namespace should I scale?*")

    def test_a_first_line_of_markup_alone_does_not_head_the_question(self):
        blocks, text = m.needs_you("```\nkubectl says 3 clusters\nWhich cluster?\n- alpha\n- beta")
        self.assertEqual(blocks[0]["text"]["text"], "*kubectl says 3 clusters*")
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["alpha", "beta"])
        self.assertEqual(_contexts(blocks), ["Which cluster?", m.WAITING])
        self.assertIn("alpha", text)
        blocks, _ = m.needs_you("**\nWhich cluster?")
        self.assertEqual(blocks[0]["text"]["text"], "*Which cluster?*")
        self.assertEqual(_contexts(blocks), [m.WAITING])
        self.assertIsNone(m.needs_you("```\n**"))

    def test_a_fence_opener_with_a_language_does_not_head_the_question(self):
        blocks, _ = m.needs_you("```bash\nWhich namespace?\n- default\n- prod")
        self.assertEqual(blocks[0]["text"]["text"], "*Which namespace?*")
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["default", "prod"])

    def test_a_markdown_link_in_the_detail_is_a_slack_link(self):
        blocks, _ = m.needs_you("Which?\nSee [runbook](https://x.example/a?b=1&c=2) or `[no](https://y.example)`.")
        self.assertEqual(
            blocks[1]["elements"][0]["text"],
            "See <https://x.example/a?b=1&amp;c=2|runbook> or `[no](https://y.example)`.",
        )

    def test_bold_in_the_detail_is_slack_bold_outside_code(self):
        blocks, _ = m.needs_you("Which pod should I restart?\n**web-1** is OOMKilled, not `**x**`.\n- web-1\n- web-2")
        self.assertEqual(blocks[1]["elements"][0]["text"], "*web-1* is OOMKilled, not `**x**`.\n- web-1\n- web-2")

    def test_a_dunder_or_a_star_inside_bold_keeps_its_characters(self):
        for detail in (
            "See https://github.com/a/b/blob/main/pkg/__init__.py now",
            "__DB_HOST__ unset",
            "**/tmp/*.log** filled",
            "re**start**ed",
        ):
            blocks, _ = m.needs_you(f"Which?\n{detail}")
            self.assertEqual(blocks[1]["elements"][0]["text"], detail)

    def test_a_link_that_is_not_safe_stays_escaped_text(self):
        blocks, _ = m.needs_you("Which?\nSee [<@U1>](javascript:alert) now.")
        self.assertEqual(blocks[1]["elements"][0]["text"], "See [&lt;@U1&gt;](javascript:alert) now.")

    def test_a_link_label_cannot_mention_anyone(self):
        blocks, _ = m.needs_you("Which?\nSee [<!channel>](https://x.example).")
        self.assertEqual(blocks[1]["elements"][0]["text"], "See <https://x.example|&lt;!channel&gt;>.")

    def test_a_nul_in_the_detail_is_dropped_rather_than_read_as_a_code_span(self):
        blocks, _ = m.needs_you("Which?\nA \x000\x00 b")
        self.assertEqual(blocks[1]["elements"][0]["text"], "A 0 b")

    def test_a_question_opening_with_a_code_span_heads_itself(self):
        blocks, text = m.needs_you("```checkout-gateway``` is in two clusters. Which?\n- seeded-a\n- seeded-b")
        self.assertIn("is in two clusters. Which?", blocks[0]["text"]["text"])
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["seeded-a", "seeded-b"])
        self.assertIn("two clusters", text)

    def test_an_italic_question_keeps_its_buttons_and_loses_its_underscores(self):
        blocks, text = m.needs_you("_Which cluster should I drain?_\n- seeded-a\n- seeded-b")
        self.assertEqual(blocks[0]["text"]["text"], "*Which cluster should I drain?*")
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["seeded-a", "seeded-b"])
        self.assertNotIn("_", text)
        blocks, _ = m.needs_you("Which pool?\n- _gpu-pool_\n- node_pool")
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["gpu-pool", "node_pool"])

    def test_a_fenced_block_before_the_question_stays_in_the_detail(self):
        table = "```\nNAME   READY\nweb-1  0/1\n```"
        blocks, _ = m.needs_you(f"{table}\nWhich pod should I restart?\n- web-1\n- web-2")
        self.assertEqual(blocks[0]["text"]["text"], "*Which pod should I restart?*")
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["web-1", "web-2"])
        self.assertEqual(_contexts(blocks), [table, m.WAITING])

    def test_the_detail_fits_slacks_limit_once_escaped(self):
        blocks, _ = m.needs_you("Question\n" + "<a> " * 400)
        detail = _contexts(blocks)[0]
        self.assertLessEqual(len(detail), m.DETAIL_MAX)
        self.assertTrue(detail.endswith("…"))
        self.assertIn("&lt;a&gt;", detail)

    def test_no_buttons_keeps_the_options_in_the_text(self):
        reason = "Which checkout-gateway did you mean?\n- seeded-reliability\n- seeded-debug"
        blocks, text = m.needs_you(reason, buttons=False)
        self.assertEqual(_buttons(blocks), [])
        self.assertEqual(_contexts(blocks), ["- seeded-reliability\n- seeded-debug", m.WAITING])
        self.assertIn("seeded-debug", text)

    def test_one_option_or_too_many_stay_in_the_text(self):
        for count in (1, p.BUTTONS_PER_ROW + 1):
            options = [f"- option {n}" for n in range(count)]
            blocks, _ = m.needs_you("\n".join(["Pick one?", *options]))
            self.assertEqual(_buttons(blocks), [], count)
            self.assertIn("option 0", _contexts(blocks)[0])

    def test_an_option_too_long_for_a_button_keeps_all_of_them_in_the_text(self):
        long = "x" * (p.BUTTON_TEXT_MAX + 1)
        blocks, _ = m.needs_you(f"Pick one?\n- short\n- {long}")
        self.assertEqual(_buttons(blocks), [])
        self.assertIn(long, _contexts(blocks)[0])

    def test_a_headline_with_a_link_keeps_the_link_alone_on_the_line_below(self):
        url = "https://example.com/" + "a" * 150
        blocks, _ = m.needs_you(f"Check the [runbook]({url}) first. Which?\n- seeded-a\n- seeded-b")
        self.assertIn("Check the runbook first. Which?", blocks[0]["text"]["text"])
        self.assertEqual(_contexts(blocks)[0], f"<{url}|runbook>")
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["seeded-a", "seeded-b"])

    def test_a_short_headline_with_a_link_keeps_the_link_alone_on_the_line_below(self):
        url = "https://github.com/acme/x/pull/412"
        blocks, _ = m.needs_you(f"Should I merge [PR #412]({url})?\n- Yes\n- No")
        self.assertEqual(_contexts(blocks)[0], f"<{url}|PR #412>")
        self.assertEqual([b["value"] for b in _buttons(blocks)], ["Yes", "No"])

    def test_a_long_question_with_a_link_shows_its_words_once(self):
        url = "https://github.com/acme/gitops/pull/412"
        question = (
            f"Should I merge [PR #412]({url}), which raises the memory limit of checkout-gateway in "
            "seeded-reliability to 512Mi, or close it and open one that rolls back the image instead?"
        )
        blocks, _ = m.needs_you(question)
        headline, detail = blocks[0]["text"]["text"].strip("*"), _contexts(blocks)[0]
        self.assertTrue(headline.endswith(p.ELLIPSIS), headline)
        self.assertTrue(detail.startswith(f"<{url}|PR #412>\n{p.ELLIPSIS}"), detail)
        self.assertNotIn(headline.removesuffix(p.ELLIPSIS), detail)

    def test_a_headline_link_is_on_its_own_line_above_the_next_sentence(self):
        url = "https://github.com/acme/gitops/pull/412"
        after = (
            "The pipeline has been red since the image bump and the on-call engineer asked for a decision "
            "before the end of the current shift."
        )
        head, rest, _ = m._question(f"Should I merge [PR #412]({url})? {after}", True)
        self.assertEqual(head, f"Should I merge [PR #412]({url})?")
        self.assertEqual(rest, [f"[PR #412]({url})\n{after}"])

    def test_a_headline_link_the_rest_of_the_line_repeats_is_not_added_again(self):
        url = "https://github.com/acme/gitops/pull/412"
        after = (
            f"The pipeline on [PR #412]({url}) has been red since the image bump and the on-call engineer "
            "asked for a decision before the end of the shift."
        )
        _head, rest, _ = m._question(f"Should I merge [PR #412]({url})? {after}", True)
        self.assertEqual(rest, [after])

    def test_a_long_question_is_never_cut_inside_an_italic_run(self):
        question = (
            "Should I roll back the payments-api deployment in the prod-east cluster to its previous revision "
            "_while the on-call engineer reads the crash loop logs and the recent change history_ or wait?"
        )
        head, rest, _ = m._question(question, True)
        self.assertEqual(head.count("_") % 2, 0, head)
        self.assertTrue(rest[0].startswith(p.ELLIPSIS), rest)

    def test_the_continuation_comes_before_a_fenced_block_above_the_question(self):
        question = (
            "Should I roll back the payments-api deployment in the prod-east cluster to its previous revision, "
            "or leave it running while the on-call engineer reads the crash loop's logs and the recent change history?"
        )
        head, rest, _ = m._question(f"```\nlog line\n```\n{question}", True)
        self.assertTrue(head.endswith(p.ELLIPSIS))
        self.assertTrue(rest[0].startswith(p.ELLIPSIS), rest)
        self.assertEqual(rest[1:], ["```", "log line", "```"])

    def test_a_cut_across_a_code_span_closes_it_and_keeps_later_markup(self):
        question = (
            f"Should I scale `{'x' * 150}` with its sidecar, or set `resources.limits.memory` and roll "
            "[it](https://example.com/back) back?"
        )
        head, rest, _ = m._question(question, True)
        self.assertGreaterEqual(len(head), m.WORD_CUT_MIN)
        self.assertEqual(head.count("`"), 2, head)
        self.assertTrue(rest[0].startswith(f"{p.ELLIPSIS}`"), rest)
        self.assertIn("`resources.limits.memory`", rest[0])
        self.assertIn("roll [it](https://example.com/back) back?", rest[0])
        self.assertIn(" with its sidecar", rest[0])

    def test_a_long_question_with_a_code_span_is_cut_outside_it_and_shown_once(self):
        question = (
            "Should I scale `checkout-gateway` in `seeded-reliability` down to zero replicas while I read the "
            "OOMKill events and the `resources.limits.memory` set on each of its containers?"
        )
        head, rest, _ = m._question(question, True)
        self.assertTrue(head.endswith(p.ELLIPSIS) and rest[0].startswith(p.ELLIPSIS), (head, rest))
        self.assertEqual(head.count("`") % 2, 0)
        self.assertEqual(head.removesuffix(p.ELLIPSIS) + " " + rest[0].removeprefix(p.ELLIPSIS), question)

    def test_a_run_across_the_limit_leaves_a_full_headline_not_a_stub(self):
        for run in (f"`{'x' * 150}`", f"**{'bold ' * 29}bold**", f"[{'label ' * 25}](https://example.com/a)"):
            question = f"Should I scale {run} now or wait until the on-call engineer has read the logs?"
            with self.subTest(run=run[:8]):
                head, rest, _ = m._question(question, True)
                self.assertGreaterEqual(len(head), m.WORD_CUT_MIN, head)
                if run.startswith("**"):
                    self.assertTrue(head.endswith(f"**{p.ELLIPSIS}") and rest[0].startswith(f"{p.ELLIPSIS}**"), (head, rest))
                self.assertTrue(head.endswith(p.ELLIPSIS) and rest[0].lstrip("[").find(p.ELLIPSIS) >= 0, (head, rest))

    def test_an_in_word_double_star_is_text_not_a_bold_run_to_close(self):
        question = (
            "Should I raise the memory limit of checkout-gateway in seeded-reliability to 2**30 bytes, or leave it and "
            "scale the deployment down to zero replicas while I read the OOMKill events and the limits on each container?"
        )
        head, rest, _ = m._question(question, True)
        self.assertEqual((head + rest[0]).count("**"), 1, (head, rest))

    def test_an_italic_run_across_the_limit_is_closed_and_reopened(self):
        question = f"Should I keep _{'the long italic run here ' * 7}for good_ or not?"
        head, rest, _ = m._question(question, True)
        self.assertGreaterEqual(len(head), m.WORD_CUT_MIN, head)
        self.assertTrue(head.endswith(f"_{p.ELLIPSIS}") and rest[0].startswith(f"{p.ELLIPSIS}_"), (head, rest))

    def test_a_sentence_end_inside_a_link_label_does_not_split_the_link(self):
        url = "https://github.com/acme/gitops/pull/412"
        question = (
            f"Should I merge [Raise checkout-gateway memory limit. Part 2]({url}) before the freeze, given that the "
            "pipeline has been red since the image bump and the on-call engineer asked for a decision?"
        )
        link = f"[Raise checkout-gateway memory limit. Part 2]({url})"
        head, rest, _ = m._question(question, True)
        self.assertTrue(head.startswith(f"Should I merge {link} before the freeze") and head.endswith(p.ELLIPSIS), head)
        self.assertEqual(rest[0].split("\n")[0], link)

    def test_a_headline_link_the_cut_rest_repeats_is_not_added_again(self):
        url = "https://github.com/acme/gitops/pull/412"
        question = (
            f"Should I merge [PR #412]({url}) now, since the pipeline has been red since the image bump and the on-call "
            f"engineer asked for a decision today, or close [PR #412]({url}) and reopen it later?"
        )
        _head, rest, _ = m._question(question, True)
        self.assertEqual(rest[0].count(f"[PR #412]({url})"), 1, rest)

    def test_a_headline_link_opens_the_detail_once(self):
        url = "https://github.com/acme/gitops/pull/412"
        blocks, _ = m.needs_you(f"Should I merge [PR #412]({url}) or [PR #412]({url})?")
        self.assertEqual(_contexts(blocks)[0], f"<{url}|PR #412>")

    def test_a_link_after_a_character_cut_stays_where_it_was_written(self):
        url = "https://github.com/acme/gitops/pull/412"
        question = f"Should I scale {'x' * 150} now that PR #412 is green, or merge [PR #412]({url}) first?"
        head, rest, _ = m._question(question, True)
        self.assertNotIn("PR #412", head)
        self.assertTrue(rest[0].endswith(f"x now that PR #412 is green, or merge [PR #412]({url}) first?"), rest)
        self.assertEqual(head.count("x") + rest[0].count("x"), 150)

    def test_a_short_headline_without_a_link_is_not_repeated_below(self):
        blocks, _ = m.needs_you("Which cluster?\n- seeded-a\n- seeded-b")
        self.assertEqual([b for b in blocks if b["type"] == "context" and b.get("block_id") != p.WAITING_BLOCK_ID], [])

    def test_a_long_first_line_shows_its_question_once(self):
        question = "Which GitOps repository should I open the pull request against to revert the ConfigMap change?"
        rest = "The GitOps state ConfigMap currently lists no managed repositories, so I cannot tell which one."
        blocks, text = m.needs_you(f"{question} {rest}")
        self.assertEqual(blocks[0]["text"]["text"], f"*{question}*")
        self.assertEqual(_contexts(blocks), [rest, m.WAITING])
        self.assertEqual(text.count(question), 1)

    def test_a_long_question_is_cut_at_a_word_and_never_ends_in_a_stop(self):
        question = (
            "Should I roll back the payments-api deployment in the prod-east cluster to its previous revision, "
            "or leave it running while the on-call engineer reads the crash loop's logs and the recent change history?"
        )
        blocks, _ = m.needs_you(question)
        headline, detail = blocks[0]["text"]["text"].strip("*"), _contexts(blocks)[0]
        self.assertTrue(headline.endswith(p.ELLIPSIS) and detail.startswith(p.ELLIPSIS), (headline, detail))
        self.assertEqual(headline[: -len(p.ELLIPSIS)] + " " + detail[len(p.ELLIPSIS) :], question)

    def test_a_long_statement_is_cut_at_a_clause_and_the_rest_opens_the_detail(self):
        head = "I found two deployments named checkout-gateway on seeded-a, one in seeded-reliability and one in seeded-debug"
        tail = "and both restart every few minutes after an OOMKill."
        blocks, _ = m.needs_you(f"{head}, {tail} Which one did you mean?")
        self.assertEqual(blocks[0]["text"]["text"], f"*{head}.*")
        self.assertEqual(_contexts(blocks)[0], f"{tail[:1].upper() + tail[1:]} Which one did you mean?")

    def test_a_long_first_line_with_no_place_to_cut_resumes_below_the_clipped_headline(self):
        first = "why " * 60
        blocks, _ = m.needs_you(first)
        headline, detail = blocks[0]["text"]["text"].strip("*"), _contexts(blocks)[0]
        self.assertLessEqual(len(headline), p.HEADLINE_MAX)
        self.assertTrue(headline.endswith(p.ELLIPSIS) and detail.startswith(p.ELLIPSIS))
        self.assertEqual(headline[: -len(p.ELLIPSIS)] + " " + detail[len(p.ELLIPSIS) :], first.strip())

    def test_a_long_first_line_of_bold_runs_is_cut_between_them_and_shown_once(self):
        first = "**why** " * 40
        head, rest, _ = m._question(first, True)
        self.assertEqual(head.count("**") % 2, 0)
        self.assertEqual(head.count("why") + rest[0].count("why"), first.count("why"))

    def test_detail_is_clipped(self):
        blocks, _ = m.needs_you("Question\n" + "y" * (m.DETAIL_MAX * 2))
        detail = _contexts(blocks)[0]
        self.assertEqual(len(detail), m.DETAIL_MAX)
        self.assertTrue(detail.endswith(p.ELLIPSIS))

    def test_the_reason_cannot_mention_anyone(self):
        blocks, text = m.needs_you("Question\n<@U123> said so. Which?\n- <!here>\n- <!channel>")
        self.assertEqual(_contexts(blocks)[0], "&lt;@U123&gt; said so. Which?")
        for mention in ("<@U123>", "<!here>", "<!channel>"):
            self.assertNotIn(mention, text)

    def test_an_empty_reason_is_no_question(self):
        self.assertIsNone(m.needs_you(""))
        self.assertIsNone(m.needs_you("  \n "))

    def test_settled_drops_the_choices_and_the_waiting_line_only(self):
        blocks, _ = m.needs_you("Which cluster?\nTwo run it. Which?\n- seeded-a\n- seeded-b")
        settled = m.needs_you_settled(blocks)
        self.assertEqual(_buttons(settled), [])
        self.assertEqual(settled, [b for b in blocks if b["type"] != "actions"][:-1])
        self.assertEqual(_contexts(settled), ["Two run it. Which?"])

    def test_settled_ends_on_the_answered_line_when_there_is_one(self):
        blocks, _ = m.needs_you("Which cluster?\n- seeded-a\n- seeded-b")
        settled = m.needs_you_settled(blocks, "✓ Priya: seeded-b")
        self.assertEqual(settled[:-1], m.needs_you_settled(blocks))
        self.assertEqual(settled[-1], {"type": "context", "elements": [{"type": "mrkdwn", "text": "✓ Priya: seeded-b"}]})

    def test_settled_keeps_a_link_beside_the_choices(self):
        link = {"type": "button", "action_id": "kage.link.0", "url": "https://example.com"}
        choice = {"type": "button", "action_id": "kage_needs.choice.0"}
        settled = m.needs_you_settled([{"type": "actions", "elements": [choice, link]}])
        self.assertEqual(settled, [{"type": "actions", "elements": [link]}])


class AnswerChoicesTest(unittest.TestCase):
    """A finished answer's closing question over its options: the needs-you rules, both orders."""

    OPTIONS = (
        "1. **Option 1 (Recommended): Fix the command**\n   Change it to `sleep infinity`. It uses no memory.\n"
        "2. **Option 2: Raise the limit**\n   Give it 512Mi."
    )

    def test_options_then_a_closing_question(self):
        shown, folded, question, options = m.answer_choices(
            f"It restarted 14 times.\n\n## Root cause\nThe command fills memory.\n\n{self.OPTIONS}\n\nWhich one?"
        )
        self.assertEqual(options, [("Fix the command", True), ("Raise the limit", False)])
        self.assertEqual(question, "Which one?")
        self.assertEqual(
            shown,
            "It restarted 14 times.\n\n1. **Fix the command** — Change it to `sleep infinity`.\n"
            "2. **Raise the limit** — Give it 512Mi.",
        )
        self.assertEqual(folded, f"## Root cause\nThe command fills memory.\n\n{self.OPTIONS}")

    def test_a_question_then_the_options_ending_the_answer(self):
        shown, folded, question, options = m.answer_choices("It runs twice.\n\nWhich should I check?\n- seeded-a\n- seeded-b")
        self.assertEqual(options, [("seeded-a", False), ("seeded-b", False)])
        self.assertEqual((shown, folded, question), ("It runs twice.", "", "Which should I check?"))

    def test_a_yes_no_question_offers_no_choice(self):
        for question in ("Want me to scale it?", "Shall I proceed?", "Should I go ahead?", "Does this look good?"):
            with self.subTest(question=question):
                self.assertIsNone(m.answer_choices(f"{self.OPTIONS}\n\n{question}"))
        self.assertIsNotNone(m.answer_choices(f"{self.OPTIONS}\n\nShall I fix the command or raise the limit?"))
        self.assertIsNotNone(m.answer_choices(f"{self.OPTIONS}\n\nHow would you like to proceed?"))

    def test_only_two_to_five_options_that_each_make_a_label(self):
        six = "\n".join(f"{i}. **Do {i}**" for i in range(1, 7))
        self.assertIsNone(m.answer_choices(f"{six}\n\nWhich one?"))
        self.assertIsNone(m.answer_choices("1. **Raise it**\n\nWhich one?"))
        self.assertIsNone(m.answer_choices("1. **Raise it**\n2. **raise it**: again\n\nWhich one?"), "a label twice")
        self.assertIsNone(m.answer_choices("Which?\n- " + "x" * (p.BUTTON_TEXT_MAX + 1) + "\n- short"))
        self.assertIsNone(m.answer_choices("1. **Raise it**\n2. **Fix it**"), "no question")

    def test_a_long_bold_lead_is_clipped_to_a_button(self):
        lead = "word " * 30
        _shown, _folded, _question, options = m.answer_choices(f"- **{lead}**\n- **short**\n\nWhich one?")
        self.assertLessEqual(len(options[0][0]), p.BUTTON_TEXT_MAX)
        self.assertTrue(options[0][0].endswith(p.ELLIPSIS))

    def test_option_lines_show_only_when_each_says_more_than_its_label(self):
        options = "- **Roll back**\n- **Fix forward**: patch it."
        shown, folded, _question, _options = m.answer_choices(f"Two ways.\n\n{options}\n\nWhich?")
        self.assertEqual(shown, "Two ways.")
        self.assertEqual(folded, options, "what the hidden lines say folds")

    def test_what_a_shown_line_leaves_out_folds(self):
        options = "- **A**: Do x. Then also y.\n- **B**: Do z."
        shown, folded, _question, _options = m.answer_choices(f"{options}\n\nWhich?")
        self.assertEqual(shown, "- **A** — Do x.\n- **B** — Do z.")
        self.assertEqual(folded, options)
        _shown, folded, _question, _options = m.answer_choices("- **A**: Do x.\n- **B**: Do z.\n\nWhich?")
        self.assertEqual(folded, "", "every line in sight whole: nothing to fold")

    def test_a_closing_question_asking_no_choice_offers_none(self):
        findings = "- pod-a is OOMKilled\n- pod-b is Pending"
        for question in ("Anything else you want me to look at?", "Need anything else?", "Any questions?"):
            with self.subTest(question=question):
                self.assertIsNone(m.answer_choices(f"{findings}\n\n{question}"))
        self.assertIsNotNone(m.answer_choices(f"{findings}\n\nWhich should I fix first?"))
        self.assertIsNotNone(m.answer_choices(f"{findings}\n\nWhat would you prefer?"))

    def test_recommended_after_the_bold_lead_is_primary_and_leaves_the_line(self):
        shown, _folded, _question, options = m.answer_choices(
            "1. **Fix it** (Recommended): use sleep.\n2. **Raise it**: give it 512Mi.\n\nWhich?"
        )
        self.assertEqual(options, [("Fix it", True), ("Raise it", False)])
        self.assertEqual(shown, "1. **Fix it** — use sleep.\n2. **Raise it** — give it 512Mi.")

    def test_without_buttons_the_options_stay_in_sight_as_written(self):
        options = "1. **Restart the pod**\n2. **Raise the limit**"
        shown, folded, question, labels = m.answer_choices(
            f"It is OOMKilled.\n\n## Why\nThe limit is low.\n\n{options}\n\nWhich would you prefer?", buttons=False
        )
        self.assertEqual(shown, f"It is OOMKilled.\n\n{options}")
        self.assertEqual(folded, "## Why\nThe limit is low.")
        self.assertEqual(question, "Which would you prefer?")
        self.assertEqual([label for label, _primary in labels], ["Restart the pod", "Raise the limit"])

    def test_only_the_first_recommended_is_primary(self):
        _s, _f, _q, options = m.answer_choices("- **A (recommended)**\n- **B (Recommended)**\n\nWhich one?")
        self.assertEqual(options, [("A", True), ("B", False)])

    def test_a_long_list_stays_fast(self):
        m.answer_choices("- x\n" * 20000 + "\nWhich one?")


class NextStepTest(unittest.TestCase):
    def test_the_last_line_declares_the_step(self):
        self.assertEqual(
            m.next_step("I couldn't find seeded-z. Check it there?\n\n[next: check seeded-a]\n"),
            ("I couldn't find seeded-z. Check it there?", "check seeded-a"),
        )

    def test_the_word_and_the_spacing_are_forgiven(self):
        self.assertEqual(m.next_step("Up.\n  [Next:   upgrade plan for\tseeded-c ]  "), ("Up.", "upgrade plan for seeded-c"))

    def test_anything_else_declares_none_and_keeps_the_text(self):
        for text in (
            "Up.",
            "Up.\n[next: check seeded-a]\nAnything else?",  # not the last line
            "Up. [next: check seeded-a]",  # not a line of its own
            "Up.\n[next: check seeded-b]\n[next: check seeded-a]",  # two steps
            "Up.\n[next: ]",
            "Up.\n[next: " + "x" * (p.BUTTON_TEXT_MAX + 1) + "]",
            "Up.\n[next: ask <@U1>]",
            "Up.\n[next: open <https://x.example|x>]",
            "Up.\n[next: **]",
            "Up.\n[next: [x] check]",
        ):
            with self.subTest(text=text):
                self.assertEqual(m.next_step(text), (text, ""))

    def test_a_label_sheds_its_bold_and_backticks(self):
        # The report format asks for ids in backticks; a button shows them as typed, so they go.
        self.assertEqual(m.next_step("Up.\n[next: check `seeded-a`]"), ("Up.", "check seeded-a"))
        self.assertEqual(m.next_step("Up.\n[next: **check seeded-a**]"), ("Up.", "check seeded-a"))
        self.assertEqual(m.next_step("Up.\n[next: scale my_app]"), ("Up.", "scale my_app"))
        # A glob's lone star is the user's words, not markup.
        self.assertEqual(m.next_step("Up.\n[next: scale app=web-* to 3]"), ("Up.", "scale app=web-* to 3"))

    def test_a_refused_step_is_still_set_aside_by_its_shape(self):
        long = "Up.\n\n[next: " + "x" * (p.BUTTON_TEXT_MAX + 1) + "]"
        self.assertEqual(m.next_step(long), (long, ""))
        self.assertEqual(m.step_line(long), ("Up.", long.split("\n")[-1]))
        self.assertEqual(m.step_line("Up. Want me to?"), ("Up. Want me to?", ""))

    def test_visible_text_takes_every_step_shaped_line_off_the_end(self):
        too_long = "Up.\n\n[next: " + "x" * (p.BUTTON_TEXT_MAX + 5) + "]"
        for text, want in (
            ("Up.\n\n[next: check seeded-a]", "Up."),
            ("Up.\n[next: a]\n[next: b]\n", "Up."),
            (too_long, "Up."),
            ("Up. [next: inline]", "Up. [next: inline]"),
            ("Up.", "Up."),
            ("[next: check]", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(m.visible_text(text), want)

    def test_any_whitespace_around_a_step_line_reads_as_none(self):
        two = "Up.\n[next: a]\x0c\n[next: b]"
        self.assertEqual(m.next_step(two), (two, ""), "a form feed hides no second step")
        self.assertEqual(m.visible_text(two), "Up.")
        self.assertEqual(m.visible_text("Up.\n\u00a0[next: b]"), "Up.", "a leading NBSP is still a step line")

    def test_a_long_blank_run_in_a_broken_step_line_does_not_backtrack(self):
        import time
        for line in ("[next:" + " " * 5000 + "x", "[next:" + " " * 5000 + "x]."):
            started = time.monotonic()
            m.visible_text("Up.\n" + line)
            m.next_step("Up.\n" + line)
            self.assertLess(time.monotonic() - started, 1.0)

    def test_a_label_with_a_bracketed_run_is_a_step_line_its_label_refuses(self):
        for line in ("[next: rotate [redacted]]", "[next: [x] check]", "[NEXT: a [b] c [d]]"):
            with self.subTest(line=line):
                self.assertEqual(m.visible_text(f"Up.\n\n{line}"), "Up.")
                self.assertEqual(m.next_step(f"Up.\n\n{line}"), (f"Up.\n\n{line}", ""))
        self.assertEqual(m.refused_step("Up.\n\n[next: rotate [redacted]]"), "rotate [redacted]")

    def test_a_markdown_link_in_a_label_is_no_button(self):
        for text in ("Up.\n[next: open [the runbook](https://x.example/r)]", "Up.\n[next: [link](https://x/?q=<@U1>)]"):
            with self.subTest(text=text):
                self.assertEqual(m.next_step(text), (text, ""))
                self.assertEqual(m.refused_step(text), "")
                self.assertEqual(m.visible_text(text), "Up.")

    def test_two_steps_or_a_deeper_bracket_on_one_line_are_no_step_line(self):
        for line in ("[next: a] or [next: b]", "[next: a [b [c]]]", "[next: a [b]", "[next: a] b]"):
            with self.subTest(line=line):
                self.assertEqual(m.visible_text(f"Up.\n{line}"), f"Up.\n{line}")
                self.assertEqual(m.refused_step(f"Up.\n{line}"), "")

    def test_refused_step_is_the_label_next_step_turns_down(self):
        long = "x" * (p.BUTTON_TEXT_MAX + 1)
        self.assertEqual(m.refused_step(f"Up.\n[next: {long}]"), long)
        self.assertEqual(m.refused_step("Up.\n[next: **rotate** [redacted]]"), "rotate [redacted]")
        for text in (
            "Up.\n[next: check seeded-a]",  # taken
            "Up.",
            "Up.\n[next: ask <@U1> [x]]",  # a mention is never said
            "Up.\n[next: a [x]]\n[next: b [y]]",  # two steps
            "Up.\n[next: [**]]",  # no letter or digit
            "Up.\n[next: [x]]\nAnything else?",  # not the last line
            "Up.\n[next: [redacted]]",  # nothing but a redacted value
            "Up.\n[next: open [the runbook](https://x.example/r) " + "x" * 80 + "]",  # a link
        ):
            with self.subTest(text=text):
                self.assertEqual(m.refused_step(text), "")

    def test_a_long_bracketed_run_in_a_broken_step_line_does_not_backtrack(self):
        import time
        for line in ("[next: " + "[a] " * 5000 + "[", "[next: [" + " " * 5000 + "x]]."):
            started = time.monotonic()
            m.visible_text("Up.\n" + line)
            m.next_step("Up.\n" + line)
            m.refused_step("Up.\n" + line)
            self.assertLess(time.monotonic() - started, 1.0)

    def test_visible_text_is_one_pass(self):
        import time
        many = "Up.\n" + "[next: x]\n" * 20000
        started = time.monotonic()
        self.assertEqual(m.visible_text(many), "Up.")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_a_crlf_answer_reads_as_an_lf_one(self):
        self.assertEqual(m.next_step("Up.\r\n\r\n[next: check seeded-a]\r\n"), ("Up.", "check seeded-a"))
        two = "Up.\r\n[next: check seeded-b]\r\n[next: check seeded-a]\r\n"
        self.assertEqual(m.next_step(two), (two, ""))

    def test_a_label_at_the_button_cap_is_kept(self):
        label = "x" * p.BUTTON_TEXT_MAX
        self.assertEqual(m.next_step(f"Up.\n[next: {label}]"), ("Up.", label))

    def test_an_answer_that_is_only_the_step(self):
        self.assertEqual(m.next_step("[next: check seeded-a]"), ("", "check seeded-a"))


if __name__ == "__main__":
    unittest.main()
