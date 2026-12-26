"""A GitHub answer with a value of a wrong type does not end a verb in a traceback.

    python3 -m unittest discover -s agents/platform/scripts -p test_providers_github_forge_answers.py

The forge's answer is another party's text. Two places of `providers/github/forge.py`
use a raw value of it before the translation: the filter for a review summary reads the
review's `body`, and the labelled proposal listing reads each hit's `number`.

The two reads of the proposal rule of an unattended write, `branch_proposals` and
`proposal_armed_states`, are strict: an answer that is not in the expected form raises
`ProposalStateUnread`, and a forge call that fails keeps its own status. The read of the
repository before the list of a branch keeps its own two errors.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from providers import AVAILABLE, ForgeUnsupported, ProposalStateUnread, RepositoryNameDiffers
from providers.base import PROPOSAL_STATE_UNREAD_CODE
from providers.validate import MAX_CONVERSATION_SIZE, MAX_PAGE_SIZE
from workspace_paths import WorkspaceError

FORGE_NAME = "github"
REPO = "acme/infra"
PROPOSAL = 7
LABEL = "stream"
# How the forge names a listing that it cannot answer.
GATEWAY_STATUS = 502
FORGE_CALL_FAILED = "FORGE_CALL_FAILED"
NOT_A_TEXT = ([["nested"]], {"a": "b"}, 7, 1.5, True)
NOT_A_NUMBER = ([5], {"n": 5}, "5", 5.5, True, False, None)
# Numbers of pull requests that fill a page and that no test asks for.
OTHER_PULLS_FROM = 1000


def github_forge() -> Any:
    """The GitHub forge as an install with no forge configuration builds it, through the package surface."""
    (cls,) = [cls for cls in AVAILABLE if cls.name == FORGE_NAME]
    (forge,) = list(cls.for_config({}))
    return forge


def pull(number: Any, title: str = "a title") -> dict[str, Any]:
    return {"number": number, "title": title, "state": "open", "labels": [], "head": {"ref": "work"}, "base": {"ref": "main"}}


def hit(number: Any) -> dict[str, Any]:
    """A row of the issues endpoint that is a pull request."""
    return {"number": number, "pull_request": {}}


def review(ident: int, body: Any) -> dict[str, Any]:
    return {"id": ident, "user": {"login": "reviewer"}, "submitted_at": f"2026-11-01T00:00:0{ident}Z", "body": body}


class Answers:
    """The transport's `api`: one answer for each path, a list of pages where the forge reads pages."""

    def __init__(self, by_path: dict[str, Any]) -> None:
        self.by_path = by_path
        self.calls: list[str] = []

    def __call__(self, method: str, path: str, *, params: dict | None = None, **_: Any) -> Any:
        self.calls.append(path)
        if path not in self.by_path:
            raise AssertionError(f"the forge made a call with no answer: {method} {path}")
        answer = self.by_path[path]
        if isinstance(answer, Pages):
            return answer.page((params or {}).get("page", 1))
        return answer


class Pages:
    def __init__(self, *pages: list) -> None:
        self.pages = pages

    def page(self, number: int) -> list:
        return self.pages[number - 1] if number <= len(self.pages) else []


class ReviewSummaryTest(unittest.TestCase):
    def view(self, reviews: list) -> dict[str, Any]:
        api = Answers(
            {
                f"repos/{REPO}/pulls/{PROPOSAL}": pull(PROPOSAL),
                f"repos/{REPO}/issues/{PROPOSAL}/comments": [],
                f"repos/{REPO}/pulls/{PROPOSAL}/comments": [],
                f"repos/{REPO}/pulls/{PROPOSAL}/reviews": reviews,
            }
        )
        return github_forge().proposal_view(api, REPO, {"number": PROPOSAL, "comments": True})

    def test_a_review_whose_body_is_not_a_text_is_left_out_and_the_view_answers(self):
        for value in NOT_A_TEXT:
            with self.subTest(body=value):
                answer = self.view([review(1, "please fix this"), review(2, value), review(3, "and this")])
                self.assertEqual(["please fix this", "and this"], [c["body"] for c in answer["comments"]])
                self.assertEqual(2, answer["commentCount"])

    def test_a_review_with_a_text_stays_and_one_with_no_text_is_left_out_as_before(self):
        no_body = {"id": 6, "user": {"login": "reviewer"}, "submitted_at": "2026-11-01T00:00:06Z"}
        answer = self.view(
            [review(1, "please fix this"), review(2, None), review(3, ""), review(4, "  \n"), review(5, "0"), no_body]
        )
        self.assertEqual([("review", "please fix this"), ("review", "0")], [(c["kind"], c["body"]) for c in answer["comments"]])


class LabelledListingTest(unittest.TestCase):
    def labelled(self, by_path: dict[str, Any]) -> tuple[dict[str, Any], Answers]:
        api = Answers(by_path)
        return github_forge().proposal_list(api, REPO, {"labels": [LABEL]}), api

    def test_a_hit_whose_number_is_not_an_integer_fails_the_listing_by_name(self):
        """A hit that is left out reads as "no pull request" to a caller that lists them
        all, so the listing does not answer with the rest."""
        for value in (*NOT_A_NUMBER, "absent"):
            with self.subTest(number=value):
                bad = {"pull_request": {}} if value == "absent" else hit(value)
                with self.assertRaises(WorkspaceError) as refused:
                    self.labelled({f"repos/{REPO}/issues": [hit(5), bad, hit(6)]})
                self.assertEqual((GATEWAY_STATUS, FORGE_CALL_FAILED), (refused.exception.status, refused.exception.fields.get("code")))
                self.assertIn("not an integer", str(refused.exception))

    def test_an_issue_with_no_usable_number_is_no_hit_and_does_not_fail_the_listing(self):
        """A row with no `pull_request` is an issue: its number is not read."""
        answer, _ = self.labelled(
            {
                f"repos/{REPO}/issues": [hit(5), {"number": [9]}, {"title": "an issue"}, hit(6)],
                f"repos/{REPO}/pulls": Pages([pull(6, "six"), pull(5, "five")]),
            }
        )
        self.assertEqual([(5, "five"), (6, "six")], [(p["number"], p["title"]) for p in answer["proposals"]])

    def test_a_pull_request_whose_number_is_not_an_integer_is_not_one_of_the_wanted(self):
        """In the scan of `/pulls`, a `number` that is `True` is not pull request 1, and a
        list or an object does not end the scan."""
        for value in NOT_A_NUMBER:
            with self.subTest(number=value):
                answer, _ = self.labelled(
                    {
                        f"repos/{REPO}/issues": [hit(1), hit(2)],
                        f"repos/{REPO}/pulls": Pages([pull(value, "not wanted"), pull(2, "two"), pull(1, "one")]),
                    }
                )
                self.assertEqual([(1, "one"), (2, "two")], [(p["number"], p["title"]) for p in answer["proposals"]])

    def test_a_full_page_that_ends_in_a_number_of_a_wrong_type_ends_the_scan_as_an_absent_number_does(self):
        """The scan stops when a page runs older than the oldest number wanted. A last row
        with no usable number reads as an absent one did: the scan stops after that page
        (four numbers wanted allow two pages), and each number still wanted is read by itself."""
        wanted = (5, 6, 7, 8)
        for value in (*NOT_A_NUMBER, "absent"):
            with self.subTest(number=value):
                last = {"title": "no number"} if value == "absent" else pull(value)
                page = [pull(OTHER_PULLS_FROM + i) for i in range(MAX_PAGE_SIZE - 1)] + [last]
                answers: dict[str, Any] = {
                    f"repos/{REPO}/issues": [hit(number) for number in wanted],
                    f"repos/{REPO}/pulls": Pages(page, page),
                }
                answers.update({f"repos/{REPO}/pulls/{number}": pull(number, f"pull {number}") for number in wanted})
                answer, api = self.labelled(answers)
                self.assertEqual(
                    [(number, f"pull {number}") for number in wanted],
                    [(p["number"], p["title"]) for p in answer["proposals"]],
                )
                self.assertEqual(1, api.calls.count(f"repos/{REPO}/pulls"))

    def test_a_full_page_that_ends_in_a_newer_number_goes_on_to_the_next_page(self):
        """The control for the test above: a last row with an integer above the oldest
        number wanted does not end the scan, and no number is read by itself."""
        wanted = (5, 6, 7, 8)
        first = [pull(OTHER_PULLS_FROM + i) for i in range(MAX_PAGE_SIZE)]
        second = [pull(number, f"pull {number}") for number in reversed(wanted)]
        answer, api = self.labelled(
            {
                f"repos/{REPO}/issues": [hit(number) for number in wanted],
                f"repos/{REPO}/pulls": Pages(first, second),
            }
        )
        self.assertEqual([(number, f"pull {number}") for number in wanted], [(p["number"], p["title"]) for p in answer["proposals"]])
        self.assertEqual([f"repos/{REPO}/issues", f"repos/{REPO}/pulls", f"repos/{REPO}/pulls"], api.calls)

    def test_the_numbers_that_github_sends_list_as_before(self):
        answer, api = self.labelled(
            {
                f"repos/{REPO}/issues": [hit(5), {"number": 9}, hit(6)],
                f"repos/{REPO}/pulls": Pages([pull(6, "six"), pull(5, "five")]),
            }
        )
        self.assertEqual([(5, "five"), (6, "six")], [(p["number"], p["title"]) for p in answer["proposals"]])
        self.assertEqual({"proposals", "count", "truncated"}, set(answer))
        self.assertEqual([f"repos/{REPO}/issues", f"repos/{REPO}/pulls"], api.calls)


class ListByBranchReadsTheRepositoryTest(unittest.TestCase):
    """Before the list of the proposals of a branch, the forge of github.com reads the
    repository and compares the name of the answer with the name that the install has."""

    REPOSITORY = f"repos/{REPO}"
    PULLS = f"repos/{REPO}/pulls"
    BY_BRANCH = {"source": "platform-agent/fix"}
    REFUSAL_STATUS = 502
    REFUSAL_CODE = "FORGE_REDIRECTED"
    REFUSAL_TEXT = (
        "The forge does not answer for the repository that this install names: its answer has another name, "
        "as for a repository that was renamed or moved. Nothing you can do from here will fix it. "
        "An administrator corrects the repository of this install; report it and stop rather than retrying."
    )

    def api(self, repository: Any) -> Answers:
        return Answers({self.REPOSITORY: repository, self.PULLS: [pull(3)]})

    def assert_refused(self, api: Answers, payload: dict | None = None) -> None:
        with self.assertRaises(WorkspaceError) as refused:
            github_forge().proposal_list(api, REPO, dict(payload or self.BY_BRANCH))
        error = refused.exception
        self.assertEqual((self.REFUSAL_STATUS, self.REFUSAL_CODE), (error.status, error.fields.get("code")))
        self.assertEqual(self.REFUSAL_TEXT, str(error))
        # The list is not read.
        self.assertEqual([self.REPOSITORY], api.calls)

    def test_the_same_name_reads_the_list(self):
        api = self.api({"full_name": REPO, "id": 1})
        answer = github_forge().proposal_list(api, REPO, dict(self.BY_BRANCH))
        self.assertEqual([3], [proposal["number"] for proposal in answer["proposals"]])
        self.assertEqual([self.REPOSITORY, self.PULLS], api.calls)

    def test_a_name_that_differs_only_by_letter_case_reads_the_list(self):
        """The list of the install's repositories compares a name without letter case too."""
        for name in (REPO.upper(), REPO.title(), "Acme/infra"):
            with self.subTest(name=name):
                api = self.api({"full_name": name})
                answer = github_forge().proposal_list(api, REPO, dict(self.BY_BRANCH))
                self.assertEqual([3], [proposal["number"] for proposal in answer["proposals"]])
                self.assertEqual([self.REPOSITORY, self.PULLS], api.calls)

    def test_another_name_is_refused_and_no_list_is_read(self):
        for name in ("other/infra", "acme/other", "acme/infra2", "acme", "infra", "", f" {REPO}", f"{REPO}/"):
            with self.subTest(name=name):
                self.assert_refused(self.api({"full_name": name}))

    def test_an_answer_with_no_name_is_a_call_that_did_not_answer_and_no_list_is_read(self):
        for node in (None, [], [{"full_name": REPO}], REPO, 7, {}, {"full_name": None}, {"full_name": 7}, {"name": "infra"}):
            with self.subTest(answer=node):
                api = self.api(node)
                with self.assertRaises(WorkspaceError) as failed:
                    github_forge().proposal_list(api, REPO, dict(self.BY_BRANCH))
                self.assertEqual((GATEWAY_STATUS, FORGE_CALL_FAILED), (failed.exception.status, failed.exception.fields.get("code")))
                self.assertEqual([self.REPOSITORY], api.calls)

    def test_each_list_of_a_branch_reads_the_repository(self):
        """Also with labels, with a target, with a state and with a page."""
        more = ({"labels": [LABEL]}, {"target": "main"}, {"state": "all"}, {"page": 2}, {"labels": [LABEL], "target": "main", "state": "closed"})
        for extra in more:
            with self.subTest(payload=extra):
                payload = {**self.BY_BRANCH, **extra}
                self.assert_refused(self.api({"full_name": "other/infra"}), payload)
                api = self.api({"full_name": REPO})
                github_forge().proposal_list(api, REPO, payload)
                self.assertEqual([self.REPOSITORY, self.PULLS], api.calls)

    def test_a_list_with_no_branch_reads_no_repository(self):
        for payload in ({}, {"state": "all"}, {"target": "main"}):
            with self.subTest(payload=payload):
                api = self.api({"full_name": "other/infra"})
                github_forge().proposal_list(api, REPO, payload)
                self.assertEqual([self.PULLS], api.calls)

    def test_a_branch_that_is_no_branch_name_is_refused_before_a_read(self):
        api = self.api({"full_name": REPO})
        with self.assertRaises(WorkspaceError):
            github_forge().proposal_list(api, REPO, {"source": "-x"})
        self.assertEqual([], api.calls)

    def test_a_request_of_another_form_with_a_branch_is_refused_before_a_read(self):
        """Each check of the request comes before the read of the repository."""
        bad = ({"target": "-bad"}, {"labels": "bug"}, {"labels": [LABEL, ""]}, {"state": "merged"}, {"page": 0}, {"limit": 0})
        for extra in bad:
            with self.subTest(payload=extra):
                api = self.api({"full_name": REPO})
                with self.assertRaises(WorkspaceError):
                    github_forge().proposal_list(api, REPO, {**self.BY_BRANCH, **extra})
                self.assertEqual([], api.calls)

    def test_a_read_of_the_repository_that_fails_passes_as_it_is_and_no_list_is_read(self):
        failure = WorkspaceError("the forge call failed", status=404, code="FORGE_NOT_FOUND")
        calls: list[str] = []

        def api(method: str, path: str, **_: Any) -> Any:
            calls.append(path)
            raise failure

        with self.assertRaises(WorkspaceError) as failed:
            github_forge().proposal_list(api, REPO, dict(self.BY_BRANCH))
        self.assertIs(failure, failed.exception)
        self.assertEqual([self.REPOSITORY], calls)

    def test_the_forge_of_an_enterprise_host_reads_no_repository(self):
        """Its transport refuses each redirect itself, so the read is for github.com only."""
        (cls,) = [cls for cls in AVAILABLE if cls.name == FORGE_NAME]
        (enterprise,) = list(cls.for_config({"forges": [{"provider": FORGE_NAME, "host": "github.example.test"}]}))
        api = self.api({"full_name": "other/infra"})
        answer = enterprise.proposal_list(api, REPO, dict(self.BY_BRANCH))
        self.assertEqual([3], [proposal["number"] for proposal in answer["proposals"]])
        self.assertEqual([self.PULLS], api.calls)


class IssueListPrStarvationTest(unittest.TestCase):
    def test_falls_back_to_search_when_pr_pages_starve_open_issues(self):
        # 10 full pages of PRs ahead of open ledger issue #1 would return 0
        # issues without the Search API `is:issue` fallback.
        full_pr_page = [hit(1000 + i) for i in range(MAX_PAGE_SIZE)]
        ledger_issue = {
            "number": 1,
            "title": "Compliance audit ledger",
            "state": "open",
            "labels": [{"name": LABEL}],
            "html_url": f"https://github.com/{REPO}/issues/1",
        }
        seen_search_params: list[dict] = []

        def api(method: str, path: str, *, params: dict | None = None, **_: Any) -> Any:
            if path == f"repos/{REPO}/issues":
                return full_pr_page
            if path == "search/issues":
                seen_search_params.append(dict(params or {}))
                return {"total_count": 1, "items": [ledger_issue]}
            raise AssertionError(f"unexpected call: {method} {path}")

        answer = github_forge().issue_list(api, REPO, {"state": "open", "labels": [LABEL], "limit": 100})
        self.assertEqual([1], [item["number"] for item in answer["issues"]])
        self.assertFalse(answer["truncated"])
        self.assertEqual(1, len(seen_search_params))
        self.assertIn("is:issue", seen_search_params[0]["q"])
        self.assertIn(f'label:"{LABEL}"', seen_search_params[0]["q"])

    def test_does_not_call_search_when_issues_fit_in_paged_walk(self):
        issue = {
            "number": 1,
            "title": "Compliance audit ledger",
            "state": "open",
            "labels": [{"name": LABEL}],
            "html_url": f"https://github.com/{REPO}/issues/1",
        }
        api = Answers({f"repos/{REPO}/issues": [hit(5), issue]})
        answer = github_forge().issue_list(api, REPO, {"state": "open", "labels": [LABEL], "limit": 100})
        self.assertEqual([1], [item["number"] for item in answer["issues"]])
        self.assertEqual([f"repos/{REPO}/issues"], api.calls)

    def test_search_fallback_preserves_fresh_issues_and_honors_incomplete_results(self):
        fresh_issue = {
            "number": 2000,
            "title": "Brand new ledger",
            "state": "open",
            "labels": [{"name": LABEL}],
            "html_url": f"https://github.com/{REPO}/issues/2000",
        }
        old_issue = {
            "number": 1,
            "title": "Older ledger",
            "state": "open",
            "labels": [{"name": LABEL}],
            "html_url": f"https://github.com/{REPO}/issues/1",
        }
        page1 = [fresh_issue] + [hit(1900 + i) for i in range(MAX_PAGE_SIZE - 1)]
        pr_page = [hit(1000 + i) for i in range(MAX_PAGE_SIZE)]

        def api_lag(_method: str, path: str, *, params: dict | None = None, **_: Any) -> Any:
            if path == f"repos/{REPO}/issues":
                return page1 if (params or {}).get("page", 1) == 1 else pr_page
            if path == "search/issues":
                # Search index lag: misses #2000, returns only #1.
                return {"total_count": 1, "incomplete_results": False, "items": [old_issue]}
            raise AssertionError(path)

        merged = github_forge().issue_list(api_lag, REPO, {"state": "open", "labels": [LABEL], "limit": 100})
        self.assertEqual([2000, 1], [item["number"] for item in merged["issues"]])
        self.assertFalse(merged["truncated"])

        def api_incomplete(_method: str, path: str, *, params: dict | None = None, **_: Any) -> Any:
            if path == f"repos/{REPO}/issues":
                return pr_page
            if path == "search/issues":
                return {"total_count": 1, "incomplete_results": True, "items": []}
            raise AssertionError(path)

        timed_out = github_forge().issue_list(api_incomplete, REPO, {"state": "open", "labels": [LABEL], "limit": 100})
        self.assertEqual([], timed_out["issues"])
        self.assertTrue(timed_out["truncated"])

        def api_total_more(_method: str, path: str, *, params: dict | None = None, **_: Any) -> Any:
            if path == f"repos/{REPO}/issues":
                return pr_page
            if path == "search/issues":
                return {"total_count": 5, "incomplete_results": False, "items": [old_issue]}
            raise AssertionError(path)

        partial = github_forge().issue_list(api_total_more, REPO, {"state": "open", "labels": [LABEL], "limit": 100})
        self.assertEqual([1], [item["number"] for item in partial["issues"]])
        self.assertTrue(partial["truncated"])

    def test_unquotable_label_skips_search_fallback(self):
        pr_page = [hit(1000 + i) for i in range(MAX_PAGE_SIZE)]
        calls: list[str] = []

        def api(_method: str, path: str, **_: Any) -> Any:
            calls.append(path)
            if path == f"repos/{REPO}/issues":
                return pr_page
            raise AssertionError(f"search fallback must not run for unquotable label: {path}")

        answer = github_forge().issue_list(api, REPO, {"state": "open", "labels": ['team "core"'], "limit": 100})
        self.assertEqual([], answer["issues"])
        self.assertTrue(answer["truncated"])
        self.assertNotIn("search/issues", calls)


# -- the reads of the proposal rule of an unattended write -----------------------

BRANCH = "feature/x"
HEAD_FILTER = "acme:feature/x"
PULLS = f"repos/{REPO}/pulls"
# The read of the repository that the branch read makes before its list on github.com,
# and an answer of it with the name that the install has.
REPOSITORY = f"repos/{REPO}"
REPOSITORY_CALL = ("GET", REPOSITORY, None)
NAMED_REPOSITORY = {"full_name": REPO}
PULL = f"repos/{REPO}/pulls/{PROPOSAL}"
REVIEWS = f"repos/{REPO}/pulls/{PROPOSAL}/reviews"
# The two states that GitHub gives a row of the pull request list.
ROW_STATES = ("open", "closed")
# What the branch read asks of the list beside the head: each state, oldest first.
LIST_QUERY = {"state": "all", "sort": "created", "direction": "asc"}
# The page size of GitHub for a call that names none.
FORGE_DEFAULT_PAGE_SIZE = 30
# The private read of the merge queue. A test that reads only the three other states puts
# a stand-in in its place.
MERGE_QUEUE_READ = "_merge_queue"
UNREAD_MERGE_QUEUE = "the merge queue state of a proposal"
# The route of GitHub's GraphQL endpoint, and the one document that the adapter posts to it.
GRAPHQL = "graphql"
MERGE_QUEUE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) {"
    " pullRequest(number: $number) { number isInMergeQueue } } }"
)
# The body of that POST for PROPOSAL of REPO.
MERGE_QUEUE_BODY = {"query": MERGE_QUEUE_QUERY, "variables": {"owner": "acme", "name": "infra", "number": PROPOSAL}}
# What GitHub adds to a GraphQL answer when it did not run the whole request.
GRAPHQL_ERRORS = [{"type": "NOT_FOUND", "path": ["repository", "pullRequest"], "message": "Could not resolve to a PullRequest."}]
# The transport of a GitHub Enterprise Server host.
SERVER_HOST_TRANSPORT = "http"
UNREAD_PROPOSALS_CUT = "the whole list of the proposals of a branch"
UNREAD_REVIEWS_CUT = "the whole list of the reviews of a proposal"
RECORDINGS = Path(__file__).resolve().parent / "testdata" / "providers" / FORGE_NAME
FORGE_FAILURE_STATUSES = (403, 404, 429, 500, 502)
NOT_A_LIST = (None, {}, {"message": "Server Error"}, "", "[]", 0, False)
NOT_AN_OBJECT = (None, [], "text", 7, True)
HEAD_SHA = "8f0c1d2e3a4b5c6d7e8f90a1b2c3d4e5f6a7b8c9"
OLDER_SHA = "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d"
# A value that takes a key out of an answer.
ABSENT = object()


def _with(node: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in {**node, **changes}.items() if value is not ABSENT}


def row(number: Any, state: Any = "open", **changes: Any) -> dict[str, Any]:
    """A row of the pull request list whose head is BRANCH in REPO and that is not merged."""
    node = {
        "number": number,
        "state": state,
        "merged_at": None,
        "merge_commit_sha": OLDER_SHA,
        "head": {"ref": BRANCH, "sha": HEAD_SHA, "repo": {"full_name": REPO}},
        "base": {"ref": "main", "repo": {"full_name": REPO}},
    }
    return _with(node, changes)


def stated_pull(**changes: Any) -> dict[str, Any]:
    """A pull request with the two fields that the strict read reads: one label and no auto-merge."""
    node = {
        "number": PROPOSAL,
        "state": "open",
        "labels": [{"name": LABEL, "color": "ededed"}],
        "auto_merge": None,
        "head": {"ref": BRANCH, "sha": HEAD_SHA},
    }
    return _with(node, changes)


def verdict(state: Any, **changes: Any) -> dict[str, Any]:
    """A review with a state, made on the head of today."""
    node = {"id": 1, "user": {"login": "reviewer"}, "state": state, "commit_id": HEAD_SHA, "submitted_at": "2026-11-01T00:00:01Z"}
    return _with(node, changes)


def queue_answer(queued: Any = False, **changes: Any) -> dict[str, Any]:
    """The GraphQL answer to the merge-queue query for PROPOSAL: not in the queue."""
    return {"data": {"repository": {"pullRequest": _with({"number": PROPOSAL, "isInMergeQueue": queued}, changes)}}}


class Served:
    """The transport's `api` as a forge that serves its lists in pages, with each call recorded.

    One answer for each path. A list is served in pages by the `per_page` and `page` of the
    call. A `Pages` holds its pages as they are. A `WorkspaceError`, as an answer or as a page,
    is raised, as the transport raises a call that failed. Each other value is the answer as
    it is.
    """

    def __init__(self, answers: dict[Any, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, dict | None]] = []
        # The body of each call that has one, as (path, body).
        self.bodies: list[tuple[str, Any]] = []

    def __call__(self, method: str, path: str, *, params: dict | None = None, body: Any = None, **_: Any) -> Any:
        self.calls.append((method, path, None if params is None else dict(params)))
        if body is not None:
            self.bodies.append((path, body))
        asked = params or {}
        if path not in self.answers:
            raise AssertionError(f"the forge made a call with no answer: {method} {path} {params}")
        answer = self.answers[path]
        page = asked.get("page", 1)
        if isinstance(answer, Pages):
            answer = answer.page(page)
        elif isinstance(answer, list):
            size = asked.get("per_page", FORGE_DEFAULT_PAGE_SIZE)
            answer = answer[(page - 1) * size : page * size]
        if isinstance(answer, WorkspaceError):
            raise answer
        return answer


class InOrder:
    """The transport's `api` for a recording: the next recorded answer for each call."""

    def __init__(self, responses: list) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict | None]] = []
        # The body of each call that has one, as (path, body).
        self.bodies: list[tuple[str, Any]] = []

    def __call__(self, method: str, path: str, *, params: dict | None = None, body: Any = None, **_: Any) -> Any:
        self.calls.append((method, path, params))
        if body is not None:
            self.bodies.append((path, body))
        return self.responses.pop(0)


def listed(answer: Any, repository: Any = NAMED_REPOSITORY) -> Served:
    """A forge that answers the pull request list of a branch with `answer`, and the read
    of the repository with `repository`."""
    return Served({REPOSITORY: repository, PULLS: answer})


def list_call(page: int) -> tuple:
    """The call of the branch read for one page of the list."""
    return ("GET", PULLS, {**LIST_QUERY, "head": HEAD_FILTER, "per_page": MAX_PAGE_SIZE, "page": page})


def forge_failure(status: int) -> WorkspaceError:
    return WorkspaceError("the forge call failed", status=status, code=FORGE_CALL_FAILED)


class ProposalReadCase(unittest.TestCase):
    def setUp(self):
        self.forge = github_forge()

    def assert_unread(self, what: str, read: Any) -> None:
        """`read` raises the refusal of a state that is not read, and names `what` in plain words."""
        with self.assertRaises(ProposalStateUnread) as refused:
            read()
        error = refused.exception
        # Not the class that a caller reads as "this forge has nowhere to ask".
        self.assertNotIsInstance(error, ForgeUnsupported)
        self.assertEqual((403, PROPOSAL_STATE_UNREAD_CODE), (error.status, error.fields.get("code")))
        self.assertEqual(f"{FORGE_NAME} cannot read {what}, so a write that depends on it is refused.", str(error))

    def assert_passes(self, error: WorkspaceError, read: Any) -> None:
        """`read` lets the error of a forge call pass as it is: its class, its status and its code."""
        with self.assertRaises(WorkspaceError) as failed:
            read()
        self.assertIs(error, failed.exception)
        self.assertNotIsInstance(failed.exception, ProposalStateUnread)
        self.assertEqual((error.status, FORGE_CALL_FAILED), (failed.exception.status, failed.exception.fields.get("code")))


class BranchProposalsTest(ProposalReadCase):
    def read(self, api: Any, branch: Any = BRANCH) -> dict[str, Any]:
        return self.forge.branch_proposals(api, REPO, {"branch": branch})

    def test_the_answer_is_each_open_proposal_and_each_closed_one_that_is_not_merged_in_the_order_of_the_list(self):
        api = listed([row(6, "closed"), row(7), row(8, "closed"), row(9)])
        self.assertEqual(
            {
                "proposals": [
                    {"number": 6, "state": "closed"},
                    {"number": 7, "state": "open"},
                    {"number": 8, "state": "closed"},
                    {"number": 9, "state": "open"},
                ]
            },
            self.read(api),
        )

    def test_a_branch_with_no_proposal_answers_an_empty_list(self):
        self.assertEqual({"proposals": []}, self.read(listed([])))

    def test_a_merged_row_is_left_out_and_a_closed_row_that_is_not_merged_stays(self):
        merged = row(4, "closed", merged_at="2026-11-01T00:00:00Z")
        answer = self.read(listed([merged, row(5, "closed"), _with(merged, {"number": 6}), row(9)]))
        self.assertEqual([{"number": 5, "state": "closed"}, {"number": 9, "state": "open"}], answer["proposals"])
        # A branch whose proposals are all merged has none that counts.
        self.assertEqual({"proposals": []}, self.read(listed([merged])))

    def test_one_list_is_asked_with_each_state_a_fixed_order_and_the_head_of_this_repository_and_is_walked_to_its_end(self):
        """Two full pages and a short page give each row, and each call carries the query of
        the list, the head with the owner of this repository, the page size and the page."""
        numbers = list(range(1, 2 * MAX_PAGE_SIZE + 2))
        api = listed([row(number, ROW_STATES[number % 2]) for number in numbers])
        answer = self.read(api)
        self.assertEqual(numbers, [proposal["number"] for proposal in answer["proposals"]])
        self.assertEqual([REPOSITORY_CALL, list_call(1), list_call(2), list_call(3)], api.calls)

    def test_a_list_whose_last_page_is_full_is_asked_for_one_more_page(self):
        numbers = list(range(1, 2 * MAX_PAGE_SIZE + 1))
        api = listed([row(number, "closed") for number in numbers])
        self.assertEqual(numbers, [proposal["number"] for proposal in self.read(api)["proposals"]])
        self.assertEqual([REPOSITORY_CALL, list_call(1), list_call(2), list_call(3)], api.calls)

    def test_a_branch_that_is_no_branch_name_is_refused_before_a_call(self):
        for branch in (None, "", 7, "-x", "a..b", "HEAD", ["feature/x"], "refs/heads/"):
            with self.subTest(branch=branch):
                api = listed([])
                with self.assertRaises(WorkspaceError) as refused:
                    self.read(api, branch)
                self.assertNotIsInstance(refused.exception, ProposalStateUnread)
                self.assertEqual([], api.calls)

    def test_a_branch_in_the_refs_heads_form_is_read_as_its_short_name(self):
        """GitHub gives the short name as the `ref` of a head, and takes it in the head filter."""
        api = listed([row(9)])
        self.assertEqual({"proposals": [{"number": 9, "state": "open"}]}, self.read(api, f"refs/heads/{BRANCH}"))
        self.assertEqual([REPOSITORY_CALL, list_call(1)], api.calls)

    def test_a_forge_call_that_fails_passes_with_its_own_status(self):
        """A failed call is no state that was not read: the error of the transport passes."""
        full = [row(number) for number in range(1, MAX_PAGE_SIZE + 1)]
        for status in FORGE_FAILURE_STATUSES:
            error = forge_failure(status)
            with self.subTest(status=status, page="first"):
                self.assert_passes(error, lambda: self.read(listed(error)))
            with self.subTest(status=status, page="second"):
                self.assert_passes(error, lambda: self.read(listed(Pages(full, error))))

    def test_a_list_answer_that_is_no_list_is_not_read(self):
        """The transport gives `None` for an empty body. That is no empty list."""
        full = [row(number) for number in range(1, MAX_PAGE_SIZE + 1)]
        for value in NOT_A_LIST:
            with self.subTest(answer=value, page="first"):
                self.assert_unread("the list of the proposals of a branch", lambda: self.read(listed(value)))
            with self.subTest(answer=value, page="second"):
                api = listed(Pages(full, value))
                self.assert_unread("the list of the proposals of a branch", lambda: self.read(api))

    def test_a_row_whose_head_is_not_read_or_is_another_head_is_not_read_and_is_not_dropped(self):
        """The list was asked with the owner and the branch as a filter, so a row with another
        head is no answer to the question. A fork that was deleted has no head repository."""
        heads = {
            "no head": ABSENT,
            "a null head": None,
            "a head that is a text": BRANCH,
            "a head that is a list": [BRANCH],
            "no ref": {"repo": {"full_name": REPO}},
            "a null ref": {"ref": None, "repo": {"full_name": REPO}},
            "a ref that is no text": {"ref": [BRANCH], "repo": {"full_name": REPO}},
            "a ref with the full name of the branch": {"ref": f"refs/heads/{BRANCH}", "repo": {"full_name": REPO}},
            "another branch": {"ref": "feature/y", "repo": {"full_name": REPO}},
            "a branch in another letter case": {"ref": BRANCH.upper(), "repo": {"full_name": REPO}},
            "no head repository": {"ref": BRANCH},
            "a null head repository": {"ref": BRANCH, "repo": None},
            "a head repository that is a text": {"ref": BRANCH, "repo": REPO},
            "a head repository with no name": {"ref": BRANCH, "repo": {}},
            "a head repository with a null name": {"ref": BRANCH, "repo": {"full_name": None}},
            "a head repository with a name that is no text": {"ref": BRANCH, "repo": {"full_name": [REPO]}},
            "a repository of another owner": {"ref": BRANCH, "repo": {"full_name": "fork/infra"}},
            "another repository of the same owner": {"ref": BRANCH, "repo": {"full_name": "acme/other"}},
        }
        merged = {"merged_at": "2026-11-01T00:00:00Z"}
        for name, head in heads.items():
            for state, more in (("open", {}), ("closed", {}), ("closed", merged)):
                with self.subTest(head=name, state=state, merged=bool(more)):
                    rows = [row(7, state), row(8, state, head=head, **more), row(9, state)]
                    self.assert_unread("the head of a proposal of a branch", lambda: self.read(listed(rows)))

    def test_a_head_repository_in_another_letter_case_is_this_repository(self):
        """GitHub compares a repository name without letter case, and it answers the name in
        the letter case of the repository, which can differ from the registered one."""
        rows = [row(9, head={"ref": BRANCH, "repo": {"full_name": REPO.upper()}})]
        self.assertEqual({"proposals": [{"number": 9, "state": "open"}]}, self.read(listed(rows)))

    def test_a_row_that_is_no_object_or_has_no_number_or_no_state_of_the_list_is_not_read(self):
        for value in NOT_AN_OBJECT:
            with self.subTest(row=value):
                self.assert_unread("a proposal of a branch", lambda: self.read(listed([row(9), value])))
        for state in ROW_STATES:
            # A number is an integer above 0: not 0, not below 0, no boolean and no text.
            for value in (*NOT_A_NUMBER, ABSENT, 0, -1, -7):
                with self.subTest(state=state, number=value):
                    self.assert_unread("the number of a proposal of a branch", lambda: self.read(listed([row(value, state)])))
        # The list gives a row the state `open` or `closed`, in small letters.
        for value in ("merged", "all", "", "OPEN", "Closed", None, ABSENT, ["open"], True, 1):
            with self.subTest(state=value):
                self.assert_unread("the state of a proposal of a branch", lambda: self.read(listed([row(8), row(9, value)])))

    def test_a_row_whose_merged_state_is_not_read_is_not_read(self):
        """The merge time is `null` or a text that is not empty. An absent one says nothing,
        and an open row has no merge time."""
        for state in ROW_STATES:
            for value in (ABSENT, "", 7, 1.5, True, False, [], ["2026-11-01T00:00:00Z"], {"at": "2026-11-01T00:00:00Z"}):
                with self.subTest(state=state, merged_at=value):
                    rows = [row(8, state, merged_at=value), row(9, state)]
                    self.assert_unread("the merged state of a proposal of a branch", lambda: self.read(listed(rows)))
        with self.subTest("an open row with a merge time"):
            rows = [row(9, merged_at="2026-11-01T00:00:00Z")]
            self.assert_unread("the merged state of a proposal of a branch", lambda: self.read(listed(rows)))

    def test_a_number_that_comes_two_times_is_not_read(self):
        """The pages of a walk are one list only when each number comes one time. A merged row
        counts here too."""
        merged = row(8, "closed", merged_at="2026-11-01T00:00:00Z")
        for rows in ([row(8), row(9), row(8)], [row(8), row(8, "closed")], [merged, row(9), row(8)], [row(8), merged], [merged, merged]):
            with self.subTest(rows=[(node["number"], node["state"], node["merged_at"]) for node in rows]):
                self.assert_unread(UNREAD_PROPOSALS_CUT, lambda: self.read(listed(rows)))

    def test_a_list_that_reaches_the_limit_with_no_short_page_is_cut_and_is_not_read(self):
        """With the real page size and limit: the forge can hold more rows behind the limit.
        The limit counts each row of the list, also a merged one."""
        merged = {"state": "closed", "merged_at": "2026-11-01T00:00:00Z"}
        for size in (MAX_CONVERSATION_SIZE, MAX_CONVERSATION_SIZE + 1, 2 * MAX_CONVERSATION_SIZE):
            for name, changes in (("open", {}), ("closed", {"state": "closed"}), ("merged", merged)):
                with self.subTest(rows=size, each=name):
                    api = listed([row(number, **changes) for number in range(1, size + 1)])
                    self.assert_unread(UNREAD_PROPOSALS_CUT, lambda: self.read(api))
                    # No call behind the limit.
                    self.assertEqual(REPOSITORY_CALL, api.calls[0])
                    pages = [params["page"] for _method, _path, params in api.calls[1:]]
                    self.assertEqual(list(range(1, MAX_CONVERSATION_SIZE // MAX_PAGE_SIZE + 1)), pages)
        with self.subTest(rows="one less than the limit"):
            api = listed([row(number, ROW_STATES[number % 2]) for number in range(1, MAX_CONVERSATION_SIZE)])
            self.assertEqual(MAX_CONVERSATION_SIZE - 1, len(self.read(api)["proposals"]))


class BranchReadReadsTheRepositoryTest(ProposalReadCase):
    """Before its list, the branch read of github.com reads the repository and compares the
    name of the answer with the name that the install has, as the list by branch does."""

    def read(self, api: Any) -> dict[str, Any]:
        return self.forge.branch_proposals(api, REPO, {"branch": BRANCH})

    def test_the_same_name_reads_the_list(self):
        api = listed([row(9)], {"full_name": REPO, "id": 1})
        self.assertEqual({"proposals": [{"number": 9, "state": "open"}]}, self.read(api))
        self.assertEqual([REPOSITORY_CALL, list_call(1)], api.calls)

    def test_a_name_that_differs_only_by_letter_case_reads_the_list(self):
        for name in (REPO.upper(), REPO.title(), "Acme/infra"):
            with self.subTest(name=name):
                api = listed([row(9)], {"full_name": name})
                self.assertEqual([9], [proposal["number"] for proposal in self.read(api)["proposals"]])
                self.assertEqual([REPOSITORY_CALL, list_call(1)], api.calls)

    def test_another_name_gets_the_refusal_of_the_list_by_branch_and_no_list_is_read(self):
        """The same class, status, code and text as the refusal of `proposal_list`."""
        first = ListByBranchReadsTheRepositoryTest
        for name in ("other/infra", "acme/other", "acme/infra2", "acme", "infra", "", f" {REPO}", f"{REPO}/"):
            with self.subTest(name=name):
                api = listed([row(9)], {"full_name": name})
                with self.assertRaises(RepositoryNameDiffers) as refused:
                    self.read(api)
                error = refused.exception
                self.assertNotIsInstance(error, ProposalStateUnread)
                self.assertEqual((first.REFUSAL_STATUS, first.REFUSAL_CODE), (error.status, error.fields.get("code")))
                self.assertEqual(first.REFUSAL_TEXT, str(error))
                self.assertEqual([REPOSITORY_CALL], api.calls)

    def test_an_answer_with_no_name_is_a_call_that_did_not_answer_and_no_list_is_read(self):
        for node in (None, [], [{"full_name": REPO}], REPO, 7, {}, {"full_name": None}, {"full_name": 7}, {"name": "infra"}):
            with self.subTest(answer=node):
                api = listed([row(9)], node)
                with self.assertRaises(WorkspaceError) as failed:
                    self.read(api)
                self.assertNotIsInstance(failed.exception, ProposalStateUnread)
                self.assertEqual((GATEWAY_STATUS, FORGE_CALL_FAILED), (failed.exception.status, failed.exception.fields.get("code")))
                self.assertEqual([REPOSITORY_CALL], api.calls)

    def test_a_read_of_the_repository_that_fails_passes_as_it_is_and_no_list_is_read(self):
        for status in FORGE_FAILURE_STATUSES:
            with self.subTest(status=status):
                error = forge_failure(status)
                api = listed([row(9)], error)
                self.assert_passes(error, lambda: self.read(api))
                self.assertEqual([REPOSITORY_CALL], api.calls)

    def test_the_forge_of_an_enterprise_host_reads_no_repository(self):
        """Its transport refuses each redirect itself, so the read is for github.com only."""
        (cls,) = [cls for cls in AVAILABLE if cls.name == FORGE_NAME]
        (enterprise,) = list(cls.for_config({"forges": [{"provider": FORGE_NAME, "host": "github.example.test"}]}))
        api = listed([row(9)], {"full_name": "other/infra"})
        self.assertEqual({"proposals": [{"number": 9, "state": "open"}]}, enterprise.branch_proposals(api, REPO, {"branch": BRANCH}))
        self.assertEqual([list_call(1)], api.calls)


class ProposalArmedStatesTest(ProposalReadCase):
    def read(self, api: Any, number: Any = PROPOSAL) -> dict[str, Any]:
        return self.forge.proposal_armed_states(api, REPO, {"number": number})

    def states(self, api: Any) -> dict[str, Any]:
        """The answer with a stand-in for the read of the merge queue, which answers "not in the queue"."""
        with mock.patch.object(type(self.forge), MERGE_QUEUE_READ, return_value=False):
            return self.read(api)

    @staticmethod
    def served(pull: Any = ABSENT, reviews: Any = ABSENT, queue: Any = ABSENT) -> Served:
        return Served(
            {
                PULL: stated_pull() if pull is ABSENT else pull,
                REVIEWS: [verdict("APPROVED")] if reviews is ABSENT else reviews,
                GRAPHQL: queue_answer() if queue is ABSENT else queue,
            }
        )

    def test_the_merge_queue_is_one_post_of_the_fixed_document_behind_the_three_reads(self):
        """One POST to the route of the GraphQL endpoint. Its body is the one fixed document, with
        the owner, the name and the number as variables. The pull request (its labels and its
        auto-merge) and its reviews were read before it."""
        cases = {
            "an approval, one label, no auto-merge": self.served(),
            "no review, no label, an auto-merge request": self.served(stated_pull(labels=[], auto_merge={"merge_method": "squash"}), []),
            "a review that asks for changes": self.served(reviews=[verdict("CHANGES_REQUESTED")]),
        }
        for name, api in cases.items():
            with self.subTest(name):
                answer = self.read(api)
                self.assertIs(False, answer["mergeQueue"])
                self.assertEqual(
                    [("GET", PULL, None), ("GET", REVIEWS, {"per_page": MAX_PAGE_SIZE, "page": 1}), ("POST", GRAPHQL, None)],
                    api.calls,
                )
                self.assertEqual([(GRAPHQL, MERGE_QUEUE_BODY)], api.bodies)
        # The document is a constant of the adapter's module, and the path of the call is the
        # route that the module names for the GraphQL endpoint.
        module = sys.modules[type(self.forge).__module__]
        self.assertEqual(MERGE_QUEUE_QUERY, module.MERGE_QUEUE_QUERY)
        self.assertEqual(GRAPHQL, module.GRAPHQL_ROUTE)

    def test_the_answer_of_the_merge_queue_is_the_fourth_state_as_it_is(self):
        for queued in (True, False):
            with self.subTest(queued=queued):
                answer = self.read(self.served(queue=queue_answer(queued)))
                self.assertEqual({"labels": [LABEL], "approvingReview": True, "autoMerge": False, "mergeQueue": queued}, answer)
                self.assertIs(queued, answer["mergeQueue"])

    def test_a_merge_queue_answer_that_is_not_in_the_expected_form_is_not_read(self):
        """No form is a plain "not in the queue": a body or a level that is no object, a key
        `errors`, a pull request that is `null`, another number, and a field that is no boolean."""
        pull_request = {"number": PROPOSAL, "isInMergeQueue": False}
        cases = {
            "a body that is no object": NOT_AN_OBJECT + ("",),
            "a body with the key `errors`": (
                {**queue_answer(), "errors": GRAPHQL_ERRORS},
                {**queue_answer(True), "errors": GRAPHQL_ERRORS},
                {**queue_answer(), "errors": []},
                {**queue_answer(), "errors": None},
                {"data": {"repository": {"pullRequest": None}}, "errors": GRAPHQL_ERRORS},
            ),
            "no data": ({}, {"data": None}, {"data": []}, {"data": "text"}, {"repository": {"pullRequest": pull_request}}),
            "no repository": ({"data": {}}, {"data": {"repository": None}}, {"data": {"repository": []}}, {"data": {"pullRequest": pull_request}}),
            "no pull request": (
                {"data": {"repository": {}}},
                {"data": {"repository": {"pullRequest": None}}},
                {"data": {"repository": {"pullRequest": []}}},
                {"data": {"repository": {"pullRequest": [pull_request]}}},
                {"data": {"repository": {"pullRequest": "text"}}},
            ),
            "another number, or no number": tuple(
                queue_answer(number=value) for value in (ABSENT, None, PROPOSAL + 1, str(PROPOSAL), float(PROPOSAL), [PROPOSAL])
            ),
            "a field that is absent or is no boolean": tuple(
                queue_answer(value) for value in (ABSENT, None, 0, 1, "false", "true", "", [], {})
            ),
        }
        for name, answers in cases.items():
            for value in answers:
                with self.subTest(name, answer=value):
                    api = self.served(queue=value)
                    self.assert_unread(UNREAD_MERGE_QUEUE, lambda: self.read(api))
                    self.assertEqual([PULL, REVIEWS, GRAPHQL], [path for _method, path, _params in api.calls])
        with self.subTest("a boolean is no number: `True` is equal to 1"):
            answers = {f"repos/{REPO}/pulls/1": stated_pull(number=1), f"repos/{REPO}/pulls/1/reviews": [], GRAPHQL: queue_answer(number=True)}
            self.assert_unread(UNREAD_MERGE_QUEUE, lambda: self.read(Served(answers), 1))

    def test_on_a_server_host_the_merge_queue_is_not_read_and_no_graphql_call_is_made(self):
        """A GitHub Enterprise Server host has the HTTP transport. The read of the merge queue is
        not built there: it raises behind the three other reads, and it posts nothing."""
        self.forge.transport = SERVER_HOST_TRANSPORT
        for queued in (False, True):
            with self.subTest(queued=queued):
                api = self.served(queue=queue_answer(queued))
                self.assert_unread(UNREAD_MERGE_QUEUE, lambda: self.read(api))
                self.assertEqual([("GET", PULL, None), ("GET", REVIEWS, {"per_page": MAX_PAGE_SIZE, "page": 1})], api.calls)
                self.assertEqual([], api.bodies)

    def test_the_merge_queue_is_read_last_and_its_answer_is_the_fourth_state(self):
        api = self.served()
        seen: list[list] = []

        def queue(forge: Any, called_api: Any, repo: str, number: int) -> bool:
            seen.append([list(called_api.calls), repo, number])
            return True

        with mock.patch.object(type(self.forge), MERGE_QUEUE_READ, queue):
            answer = self.read(api)
        self.assertEqual({"labels": [LABEL], "approvingReview": True, "autoMerge": False, "mergeQueue": True}, answer)
        self.assertEqual([[api.calls, REPO, PROPOSAL]], seen)
        self.assertEqual([PULL, REVIEWS], [path for _method, path, _params in api.calls])

    def test_the_answer_has_four_keys_and_each_of_the_three_states_is_exactly_true_or_false(self):
        for pull, reviews in ((stated_pull(), []), (stated_pull(auto_merge={}), [verdict("APPROVED")])):
            answer = self.states(self.served(pull, reviews))
            self.assertEqual({"labels", "approvingReview", "autoMerge", "mergeQueue"}, set(answer))
            for key in ("approvingReview", "autoMerge", "mergeQueue"):
                self.assertIsInstance(answer[key], bool, key)

    def test_a_number_that_is_no_item_number_is_refused_before_a_call(self):
        for number in (None, 0, -1, True, "7", 7.0, [7]):
            with self.subTest(number=number):
                api = self.served()
                with self.assertRaises(WorkspaceError) as refused:
                    self.read(api, number)
                self.assertNotIsInstance(refused.exception, ProposalStateUnread)
                self.assertEqual([], api.calls)

    def test_a_forge_call_that_fails_passes_with_its_own_status(self):
        """For the read of the pull request, for the read of its reviews and for the read of the
        merge queue."""
        for status in FORGE_FAILURE_STATUSES:
            error = forge_failure(status)
            with self.subTest(call="the pull request", status=status):
                api = self.served(pull=error)
                self.assert_passes(error, lambda: self.read(api))
                self.assertEqual([PULL], [path for _method, path, _params in api.calls])
            with self.subTest(call="the reviews", status=status):
                self.assert_passes(error, lambda: self.read(self.served(reviews=error)))
            with self.subTest(call="a later page of the reviews", status=status):
                later = Pages([verdict("APPROVED")] * MAX_PAGE_SIZE, error)
                self.assert_passes(error, lambda: self.read(self.served(reviews=later)))
            with self.subTest(call="the merge queue", status=status):
                api = self.served(queue=error)
                self.assert_passes(error, lambda: self.read(api))
                self.assertEqual([PULL, REVIEWS, GRAPHQL], [path for _method, path, _params in api.calls])

    def test_a_pull_request_answer_that_is_no_object_is_not_read_and_the_reviews_are_not_asked(self):
        for value in NOT_AN_OBJECT:
            with self.subTest(answer=value):
                api = self.served(pull=value)
                self.assert_unread("the proposal", lambda: self.read(api))
                self.assertEqual([PULL], [path for _method, path, _params in api.calls])

    def test_a_pull_request_answer_with_another_number_is_not_read_and_the_reviews_are_not_asked(self):
        """The answer must be the pull request that was asked for."""
        for value in (ABSENT, None, PROPOSAL + 1, str(PROPOSAL), float(PROPOSAL), [PROPOSAL]):
            with self.subTest(number=value):
                api = self.served(pull=stated_pull(number=value))
                self.assert_unread("the proposal", lambda: self.read(api))
                self.assertEqual([PULL], [path for _method, path, _params in api.calls])
        with self.subTest("a boolean is no number: `True` is equal to 1"):
            api = Served({f"repos/{REPO}/pulls/1": stated_pull(number=True)})
            self.assert_unread("the proposal", lambda: self.read(api, 1))

    def test_labels_that_are_absent_or_no_list_of_names_are_not_read(self):
        """Absent labels are not "no label"."""
        cases = {
            "absent": ABSENT,
            "null": None,
            "a text": LABEL,
            "an empty text": "",
            "an object": {"name": LABEL},
            "an empty object": {},
            "a number": 7,
            "false": False,
            "an item that is a text": [LABEL],
            "an item that is null": [None],
            "an item that is a list": [[LABEL]],
            "an item with no name": [{"color": "ededed"}],
            "an item with a null name": [{"name": None}],
            "an item with a name that is a number": [{"name": 7}],
            "an item with a name that is a list": [{"name": [LABEL]}],
            "a bad item behind a good one": [{"name": LABEL}, {"id": 5}],
        }
        for name, labels in cases.items():
            with self.subTest(labels=name):
                api = self.served(stated_pull(labels=labels))
                self.assert_unread("the labels of a proposal", lambda: self.read(api))
                self.assertEqual([PULL], [path for _method, path, _params in api.calls])

    def test_the_labels_are_the_names_in_the_order_of_the_forge(self):
        names = ["approved", "go", "lgtm", "size/L", "dependencies", "needs-ok-to-test", "risk:medium", ""]
        for wanted in ([], names):
            with self.subTest(labels=wanted):
                pull = stated_pull(labels=[{"id": index, "name": name} for index, name in enumerate(wanted)])
                self.assertEqual(wanted, self.states(self.served(pull))["labels"])

    def test_an_auto_merge_key_that_is_absent_or_no_null_and_no_object_is_not_read(self):
        """An absent key and `null` are two answers."""
        for value in (ABSENT, False, True, 0, 1, "", "squash", [], [{}]):
            with self.subTest(auto_merge=value):
                api = self.served(stated_pull(auto_merge=value))
                self.assert_unread("the auto-merge state of a proposal", lambda: self.read(api))
                self.assertEqual([PULL], [path for _method, path, _params in api.calls])

    def test_a_null_auto_merge_is_false_and_an_object_is_true(self):
        for value, wanted in ((None, False), ({}, True), ({"enabled_by": {"login": "reviewer"}, "merge_method": "squash"}, True)):
            with self.subTest(auto_merge=value):
                self.assertIs(wanted, self.states(self.served(stated_pull(auto_merge=value)))["autoMerge"])

    def test_a_review_answer_that_is_no_list_is_not_read(self):
        """An empty body is not "no review"."""
        full = [verdict("APPROVED")] * MAX_PAGE_SIZE
        for value in NOT_A_LIST:
            with self.subTest(answer=value, page="first"):
                self.assert_unread("the reviews of a proposal", lambda: self.read(self.served(reviews=value)))
            with self.subTest(answer=value, page="second"):
                self.assert_unread("the reviews of a proposal", lambda: self.read(self.served(reviews=Pages(full, value))))

    def test_a_review_list_with_more_rows_than_the_limit_is_cut_and_is_not_read(self):
        """With the real page size and limit. An approval in the part that was read does not help."""
        for size in (MAX_CONVERSATION_SIZE + 1, 2 * MAX_CONVERSATION_SIZE):
            with self.subTest(reviews=size):
                api = self.served(reviews=[verdict("APPROVED")] * size)
                self.assert_unread(UNREAD_REVIEWS_CUT, lambda: self.read(api))
                pages = [params["page"] for _method, path, params in api.calls if path == REVIEWS]
                self.assertEqual(list(range(1, MAX_CONVERSATION_SIZE // MAX_PAGE_SIZE + 2)), pages)
        with self.subTest(reviews="the limit"):
            reviews = [verdict("COMMENTED")] * (MAX_CONVERSATION_SIZE - 1) + [verdict("APPROVED")]
            self.assertIs(True, self.states(self.served(reviews=reviews))["approvingReview"])

    def test_each_known_review_state_is_read_and_only_approved_is_an_approval(self):
        """The known states. A dismissed approval has the state `DISMISSED` on GitHub."""
        known = {"APPROVED": True, "CHANGES_REQUESTED": False, "COMMENTED": False, "DISMISSED": False, "PENDING": False}
        for state, wanted in known.items():
            with self.subTest(state=state):
                self.assertIs(wanted, self.states(self.served(reviews=[verdict(state)]))["approvingReview"])
        without_approval = [verdict(state) for state in known if state != "APPROVED"]
        self.assertIs(False, self.states(self.served(reviews=without_approval))["approvingReview"])
        self.assertIs(False, self.states(self.served(reviews=[]))["approvingReview"])

    def test_a_review_with_a_state_that_the_list_does_not_know_is_not_read_and_is_not_dropped(self):
        """Also behind an approval: each review of the list is read."""
        unknown = ("approved", "Approved", "APPROVED ", "", "REJECTED", "MERGED", None, ABSENT, 7, True, ["APPROVED"], {"state": "APPROVED"})
        for state in unknown:
            for before in ([], [verdict("APPROVED")]):
                with self.subTest(state=state, behind_an_approval=bool(before)):
                    api = self.served(reviews=[*before, verdict(state), verdict("COMMENTED")])
                    self.assert_unread("the state of a review of a proposal", lambda: self.read(api))
        for value in NOT_AN_OBJECT + ("APPROVED",):
            with self.subTest(review=value):
                api = self.served(reviews=[verdict("APPROVED"), value])
                self.assert_unread("a review of a proposal", lambda: self.read(api))

    def test_one_approval_in_a_later_page_counts(self):
        reviews = [verdict("COMMENTED")] * (2 * MAX_PAGE_SIZE) + [verdict("APPROVED")]
        api = self.served(reviews=reviews)
        self.assertIs(True, self.states(api)["approvingReview"])
        pages = [params for _method, path, params in api.calls if path == REVIEWS]
        self.assertEqual([{"per_page": MAX_PAGE_SIZE, "page": page} for page in (1, 2, 3)], pages)

    def test_a_dismissed_approval_alone_is_no_approval(self):
        self.assertIs(False, self.states(self.served(reviews=[verdict("DISMISSED")]))["approvingReview"])
        self.assertIs(False, self.states(self.served(reviews=[verdict("DISMISSED"), verdict("COMMENTED")]))["approvingReview"])
        # The approval of another reviewer, which is not dismissed, counts beside it.
        self.assertIs(True, self.states(self.served(reviews=[verdict("DISMISSED"), verdict("APPROVED")]))["approvingReview"])

    def test_an_approval_of_an_older_head_counts(self):
        """The contract: the head that a review was made on is not compared."""
        older = verdict("APPROVED", commit_id=OLDER_SHA)
        self.assertNotEqual(older["commit_id"], stated_pull()["head"]["sha"])
        self.assertIs(True, self.states(self.served(reviews=[older]))["approvingReview"])
        # Also where the reviewer asked for changes on the newer head.
        self.assertIs(True, self.states(self.served(reviews=[older, verdict("CHANGES_REQUESTED")]))["approvingReview"])


class KeysRead(dict):
    """A payload that records each key that a read asks of it."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.read: set[str] = set()

    def get(self, key: str, default: Any = None) -> Any:
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key: str) -> Any:
        self.read.add(key)
        return super().__getitem__(key)


class ProposalReadTypesTest(ProposalReadCase):
    """The exact types of the two answers: plain dicts and lists, integers, texts and booleans."""

    def recorded(self, *names: str) -> Any:
        return json.loads(RECORDINGS.joinpath(*names).read_text())

    def assert_branch_answer_types(self, answer: Any) -> None:
        self.assertIs(dict, type(answer))
        self.assertEqual({"proposals"}, set(answer))
        self.assertIs(list, type(answer["proposals"]))
        for proposal in answer["proposals"]:
            self.assertIs(dict, type(proposal))
            self.assertEqual({"number", "state"}, set(proposal))
            self.assertIs(int, type(proposal["number"]))
            self.assertGreater(proposal["number"], 0)
            self.assertIs(str, type(proposal["state"]))
            self.assertIn(proposal["state"], ROW_STATES)

    def assert_armed_answer_types(self, answer: Any) -> None:
        self.assertIs(dict, type(answer))
        self.assertEqual({"labels", "approvingReview", "autoMerge", "mergeQueue"}, set(answer))
        self.assertIs(list, type(answer["labels"]))
        for name in answer["labels"]:
            # The names, never the label objects of the forge.
            self.assertIs(str, type(name))
        for key in ("approvingReview", "autoMerge", "mergeQueue"):
            self.assertIs(bool, type(answer[key]), key)

    def test_the_answer_of_the_branch_read_is_a_plain_dict_with_a_plain_list_of_rows_of_a_number_and_a_state(self):
        fixture = self.recorded("branch-proposals.json")
        answers = {
            "an empty list": self.forge.branch_proposals(listed([]), REPO, {"branch": BRANCH}),
            "open and closed rows": self.forge.branch_proposals(
                listed([row(9), row(1), row(7, "closed"), row(6, "closed", merged_at="2026-11-01T00:00:00Z")]),
                REPO,
                {"branch": BRANCH},
            ),
            "the recorded answers": self.forge.branch_proposals(
                InOrder([NAMED_REPOSITORY, *fixture["responses"]]), REPO, dict(fixture["payload"])
            ),
        }
        self.assertEqual({"proposals": []}, answers["an empty list"])
        self.assertEqual([9, 1, 7], [proposal["number"] for proposal in answers["open and closed rows"]["proposals"]])
        self.assertEqual(1, len(answers["the recorded answers"]["proposals"]))
        for name, answer in answers.items():
            with self.subTest(name):
                self.assert_branch_answer_types(answer)
        # A row whose number is 0, below 0, a boolean or a text is not read: it is in no answer.
        for number in (0, -1, True, False, "7"):
            for state in ROW_STATES:
                with self.subTest(number=number, state=state):
                    api = listed([row(9, state), row(number, state)])
                    self.assert_unread(
                        "the number of a proposal of a branch",
                        lambda: self.forge.branch_proposals(api, REPO, {"branch": BRANCH}),
                    )

    def test_the_answer_that_the_states_read_builds_is_a_plain_dict_of_label_names_and_three_plain_booleans(self):
        """The one private read of the merge queue has a stand-in here that gives `False`: the
        cases are on the three other states. The types are those of the whole answer."""
        folder = "proposal-armed-states"
        recorded_pull = self.recorded(folder, "pull.json")
        labelled = stated_pull(labels=[{"id": 1, "name": "a"}, {"id": 2, "name": "b"}], auto_merge={"merge_method": "squash"})
        cases = {
            "no label, no review, no auto-merge": (
                Served({PULL: stated_pull(labels=[]), REVIEWS: []}),
                PROPOSAL,
                {"labels": [], "approvingReview": False, "autoMerge": False, "mergeQueue": False},
            ),
            "labels, an approval and an auto-merge request": (
                Served({PULL: labelled, REVIEWS: [verdict("COMMENTED"), verdict("APPROVED")]}),
                PROPOSAL,
                {"labels": ["a", "b"], "approvingReview": True, "autoMerge": True, "mergeQueue": False},
            ),
            "the recorded answers": (
                InOrder([recorded_pull, self.recorded(folder, "reviews-page-1.json")]),
                recorded_pull["number"],
                {
                    "labels": [item["name"] for item in recorded_pull["labels"]],
                    "approvingReview": True,
                    "autoMerge": False,
                    "mergeQueue": False,
                },
            ),
        }
        for name, (api, number, wanted) in cases.items():
            with self.subTest(name):
                with mock.patch.object(type(self.forge), MERGE_QUEUE_READ, return_value=False):
                    answer = self.forge.proposal_armed_states(api, REPO, {"number": number})
                self.assert_armed_answer_types(answer)
                self.assertEqual(wanted, answer)

    def test_each_read_reads_one_key_of_its_payload(self):
        """The branch read reads `branch`, and the states read reads `number`."""
        payload = KeysRead({"branch": BRANCH, "number": PROPOSAL})
        self.forge.branch_proposals(listed([]), REPO, payload)
        self.assertEqual({"branch"}, payload.read)
        payload = KeysRead({"branch": BRANCH, "number": PROPOSAL})
        with mock.patch.object(type(self.forge), MERGE_QUEUE_READ, return_value=False):
            self.forge.proposal_armed_states(Served({PULL: stated_pull(), REVIEWS: []}), REPO, payload)
        self.assertEqual({"number"}, payload.read)
        # Each key alone is a whole payload.
        self.assertEqual({"proposals": []}, self.forge.branch_proposals(listed([]), REPO, {"branch": BRANCH}))
        api = Served({PULL: stated_pull(), REVIEWS: [], GRAPHQL: queue_answer()})
        self.assertEqual(
            {"labels": [LABEL], "approvingReview": False, "autoMerge": False, "mergeQueue": False},
            self.forge.proposal_armed_states(api, REPO, {"number": PROPOSAL}),
        )


class RecordedProposalReadsTest(ProposalReadCase):
    """The answers of GitHub that are recorded below `testdata/providers/github/`."""

    def test_the_recorded_list_of_a_branch_answers_its_closed_proposal_and_leaves_the_merged_one_out(self):
        fixture = json.loads((RECORDINGS / "branch-proposals.json").read_text())
        (page,) = fixture["responses"]
        self.assertEqual([(4307, False), (4318, True)], [(node["number"], node["merged_at"] is not None) for node in page])
        # The recording holds the list. The answer of the read of the repository comes before it.
        api = InOrder([NAMED_REPOSITORY, *fixture["responses"]])
        answer = self.forge.branch_proposals(api, REPO, dict(fixture["payload"]))
        self.assertEqual({"proposals": [{"number": 4307, "state": "closed"}]}, answer)
        self.assertEqual([], api.responses)
        head = f"acme:{fixture['payload']['branch']}"
        list_read = ("GET", PULLS, {**LIST_QUERY, "head": head, "per_page": MAX_PAGE_SIZE, "page": 1})
        self.assertEqual([REPOSITORY_CALL, list_read], api.calls)

    def test_the_recorded_pull_request_its_reviews_and_its_merge_queue_answer_give_the_four_states(self):
        """The recording of this read is in a folder of its own, one file for each call: a top file
        of the recordings is replayed through the method of its name on github.com and on a GitHub
        Enterprise Server host with one expected answer, and on that host this read raises."""
        folder = RECORDINGS / "proposal-armed-states"
        pull = json.loads((folder / "pull.json").read_text())
        reviews = json.loads((folder / "reviews-page-1.json").read_text())
        queue = json.loads((folder / "merge-queue.json").read_text())
        number = pull["number"]
        # The pull request answer holds each label of a pull request with many labels.
        names = ["approved", "go", "lgtm", "size/L", "dependencies", "needs-ok-to-test", "risk:medium"]
        api = InOrder([pull, reviews, queue])
        answer = self.forge.proposal_armed_states(api, REPO, {"number": number})
        self.assertEqual({"labels": names, "approvingReview": True, "autoMerge": False, "mergeQueue": False}, answer)
        self.assertEqual([], api.responses)
        self.assertEqual(
            [
                ("GET", f"repos/{REPO}/pulls/{number}", None),
                ("GET", f"repos/{REPO}/pulls/{number}/reviews", {"per_page": MAX_PAGE_SIZE, "page": 1}),
                ("POST", GRAPHQL, None),
            ],
            api.calls,
        )
        variables = {"owner": "acme", "name": "infra", "number": number}
        self.assertEqual([(GRAPHQL, {"query": MERGE_QUEUE_QUERY, "variables": variables})], api.bodies)
        # The recorded answer is the whole body of GitHub: three levels and the two fields.
        self.assertEqual({"data": {"repository": {"pullRequest": {"number": number, "isInMergeQueue": False}}}}, queue)


class OnePageIssueListTest(unittest.TestCase):
    """`onePage`: one `/issues` request, and `truncated` judged on its rows, pull requests counted."""

    @staticmethod
    def row(number: int) -> dict[str, Any]:
        return {"number": number, "title": "an issue", "state": "open", "labels": [{"name": LABEL}]}

    def listed(self, rows: list) -> tuple[dict[str, Any], Answers]:
        # A second page that must not be read, and no search answer at all.
        api = Answers({f"repos/{REPO}/issues": Pages(rows, [self.row(9999)])})
        return github_forge().issue_list(api, REPO, {"state": "open", "limit": MAX_PAGE_SIZE, "onePage": True}), api

    def test_a_page_that_is_not_full_is_the_whole_answer_in_one_request(self):
        rows = [hit(OTHER_PULLS_FROM + n) for n in range(40)] + [self.row(n) for n in range(1, 60)]
        answer, api = self.listed(rows)
        self.assertEqual(len(rows), MAX_PAGE_SIZE - 1)
        self.assertEqual([item["number"] for item in answer["issues"]], list(range(1, 60)))
        self.assertEqual(answer["issues"][0]["labels"], [LABEL])
        self.assertEqual((answer["count"], answer["truncated"]), (59, False))
        self.assertEqual(api.calls, [f"repos/{REPO}/issues"])

    def test_a_full_page_is_truncated_whatever_it_holds_and_no_other_request_follows(self):
        pulls = [hit(OTHER_PULLS_FROM + n) for n in range(MAX_PAGE_SIZE)]
        for name, rows, issues in (
            ("pull requests only", pulls, 0),
            ("one issue among them", pulls[1:] + [self.row(1)], 1),
            ("issues only", [self.row(n) for n in range(1, MAX_PAGE_SIZE + 1)], MAX_PAGE_SIZE),
        ):
            with self.subTest(page=name):
                answer, api = self.listed(rows)
                self.assertEqual((answer["count"], answer["truncated"]), (issues, True))
                self.assertEqual(api.calls, [f"repos/{REPO}/issues"])

    def test_without_the_field_a_full_page_of_pull_requests_is_read_past_as_before(self):
        pulls = [hit(OTHER_PULLS_FROM + n) for n in range(MAX_PAGE_SIZE)]
        api = Answers({f"repos/{REPO}/issues": Pages(pulls, [self.row(1)])})
        answer = github_forge().issue_list(api, REPO, {"state": "open", "limit": MAX_PAGE_SIZE})
        self.assertEqual(([item["number"] for item in answer["issues"]], answer["truncated"]), ([1], False))
        self.assertEqual(api.calls, [f"repos/{REPO}/issues"] * 2)

    def test_a_listing_with_an_exclusion_still_goes_to_the_search(self):
        api = Answers({"search/issues": {"total_count": 1, "items": [self.row(1)]}})
        answer = github_forge().issue_list(
            api, REPO, {"state": "open", "limit": MAX_PAGE_SIZE, "excludeLabels": ["skip"], "onePage": True}
        )
        self.assertEqual([item["number"] for item in answer["issues"]], [1])
        self.assertEqual(api.calls, ["search/issues"])


if __name__ == "__main__":
    unittest.main()
