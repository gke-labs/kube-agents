"""Tests for proposal_listing: the broker's shared listing of the install's open proposals.

The four ways a refresh ends, the read time and the age rule of an answer,
the "unknown" answer, the position a held pass keeps, the first refresh after
a start, a proposal the broker opened, and the lag and age an operator reads.
"""

from __future__ import annotations

import gc
import sys
import threading
import unittest
import weakref
from collections import deque
from types import SimpleNamespace

import forge_budget
import proposal_listing
import providers
import vcs_readings
from forge_budget import ForgeBudget
from proposal_listing import ProposalListing
from workspace_paths import WorkspaceError

HOST = "forge.example"
BITBUCKET_HOST = "bb.example"
INSTALL = "kube-agents[bot]"
START = 1_800_000_000.0
# How long a test waits on the timer thread before calling it hung.
THREAD_WAIT_SECONDS = 30.0
# What a forge's refusal asks the caller to wait: longer than the pass's own retry.
FORGE_WAIT_SECONDS = 300.0
# A forge wait longer than the refresh interval and shorter than the budget's longest hold.
LONG_FORGE_WAIT_SECONDS = 1800.0
A, B, C = (f"fake:{HOST}/acme/{name}" for name in ("a", "b", "c"))


def proposal(number, author="kube-agents", source="agent/fix", labels=("risk:low",), updated="2026-12-01T00:00:00Z"):
    return {
        "number": number,
        "author": author,
        "source": source,
        "sourceRepo": "acme/a",
        "labels": list(labels),
        "updated": updated,
        "title": "not kept",
        "state": "open",
    }


def refusal(code, status, **fields):
    return WorkspaceError("refused", status=status, code=code, **fields)


class Clock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now


class FakeForge:
    """Answers the open-proposal listing from memory, a page at a time."""

    name = "fake"
    hosts = (HOST,)

    def __init__(self):
        self.proposals: dict[str, list[dict]] = {}
        self.errors: dict[str, list[Exception]] = {}
        self.page_size = 100
        self.ignores_page = False
        self.listed: list[tuple[str, int, str]] = []
        self.budget: ForgeBudget | None = None
        self.whoami_calls = 0
        self.login = INSTALL
        self.on_list = None

    def whoami(self, api):
        return None

    def proposal_list(self, api, repo, payload):
        job = self.budget.current_job() if self.budget is not None else ""
        self.listed.append((repo, payload["page"], job))
        if self.on_list is not None:
            self.on_list(repo)
        assert payload["state"] == "open"
        queued = self.errors.get(repo)
        if queued:
            raise queued.pop(0)
        items = self.proposals.get(repo, [])
        start = 0 if self.ignores_page else (payload["page"] - 1) * self.page_size
        page = items[start : start + self.page_size]
        return {"proposals": page, "count": len(page), "truncated": len(page) >= self.page_size}


class FakeTransport:
    def __init__(self, forge):
        self.forge = forge
        self.api = lambda *args, **kwargs: None

    def whoami(self):
        self.forge.whoami_calls += 1
        return self.forge.login


class FakeRegistry:
    def __init__(self, forge):
        self.forge = forge

    def resolve(self, locator):
        host, _, path = str(locator).partition("/")
        if host != HOST:
            raise WorkspaceError("no forge serves that host", status=501)
        return self.forge, path


class ListingCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.forge = FakeForge()
        self.managed = [A, B]
        self.budget = None
        self.listing = self.make()

    def make(self, budget=None):
        self.budget = budget
        self.forge.budget = budget
        return ProposalListing(
            registry=FakeRegistry(self.forge),
            transport_for=lambda forge, repo: FakeTransport(forge),
            managed_repositories=lambda: list(self.managed),
            budget=budget,
            clock=self.clock,
            monotonic=self.clock,
        )

    def answers(self, **kwargs):
        return {item["repository"]: item for item in self.listing.read(**kwargs)["repositories"]}


class RefreshOutcomes(ListingCase):
    def test_a_returned_list_is_stored_with_the_install_s_own_rows_only(self):
        self.forge.proposals["acme/a"] = [proposal(1), proposal(2, author="alice"), proposal(3, source="incident/x")]
        self.assertIsNone(self.listing.run_pass())
        a = self.answers()[A]
        self.assertEqual(a["state"], "listed")
        self.assertEqual([row["number"] for row in a["proposals"]], [1, 3])
        self.assertEqual(
            a["proposals"][0],
            {
                "number": 1,
                "source": "agent/fix",
                "sourceRepo": "acme/a",
                "labels": ["risk:low"],
                "updated": "2026-12-01T00:00:00Z",
            },
        )
        self.assertEqual(a["login"], INSTALL)
        self.assertEqual(a["readAt"], "2027-01-15T08:00:00Z")
        self.assertEqual(self.answers()[B]["proposals"], [])

    def test_the_listing_is_paged_to_its_end(self):
        self.forge.page_size = 2
        self.forge.proposals["acme/a"] = [proposal(n) for n in range(1, 6)]
        self.listing.run_pass()
        self.assertEqual(len(self.answers()[A]["proposals"]), 5)
        self.assertEqual([page for repo, page, _ in self.forge.listed if repo == "acme/a"], [1, 2, 3])

    def test_a_failure_keeps_the_listing_a_repository_has(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.clock.now += 600
        self.assertIsNone(self.listing.run_pass())
        a = self.answers()[A]
        self.assertEqual((a["state"], a["age"]), ("listed", 600))
        self.assertEqual([row["number"] for row in a["proposals"]], [1])

    def test_a_failure_on_a_repository_never_listed_is_counted_and_answers_read_failed(self):
        # Before any refresh is tried the reason is "never_listed"; once one
        # has failed it is "read_failed" with the count, until a refresh lists it.
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAVAILABLE", 503), TimeoutError(), refusal("FORGE_CALL_FAILED", 502)]
        self.assertEqual(
            self.answers()[A],
            {"repository": A, "path": "acme/a", "state": "unknown", "reason": "never_listed", "failures": 0, "detail": proposal_listing.NEVER_LISTED_DETAIL},
        )
        for expected in (1, 2, 3):
            self.listing.run_pass()
            self.assertEqual(
                self.answers()[A],
                {
                    "repository": A,
                    "path": "acme/a",
                    "state": "unknown",
                    "reason": "read_failed",
                    "failures": expected,
                    "detail": proposal_listing.READ_FAILED_DETAIL % expected,
                },
            )
        self.assertIn("the last 3 refreshes of this repository failed", self.answers()[A]["detail"])
        self.listing.run_pass()
        a = self.answers()[A]
        self.assertEqual(a["state"], "listed")
        self.assertNotIn("reason", a)
        self.assertNotIn("detail", a)

    def test_a_failure_on_a_repository_that_has_a_listing_does_not_answer_read_failed(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        self.forge.errors["acme/a"] = [TimeoutError()]
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["state"], "listed")
        a = self.answers(max_age=60)[A]
        self.assertEqual((a["state"], a["reason"]), ("unknown", "too_old"))

    def test_an_answer_that_cannot_be_read_is_a_failure(self):
        self.forge.proposals["acme/a"] = [{"number": "7", "author": "kube-agents"}]
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["failures"], 1)

    def test_a_server_that_ignores_the_page_is_a_failure_and_not_a_loop(self):
        self.forge.page_size = 2
        self.forge.ignores_page = True
        self.forge.proposals["acme/a"] = [proposal(1), proposal(2), proposal(3)]
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["failures"], 1)
        self.assertEqual(len([1 for repo, _, _ in self.forge.listed if repo == "acme/a"]), 2)

    def test_a_repository_the_forge_refuses_as_missing_or_unreadable_has_no_listing_and_no_failure(self):
        for code, status in (("FORGE_NOT_FOUND", 404), ("FORGE_FORBIDDEN", 403)):
            with self.subTest(code=code):
                self.listing = self.make()
                self.forge.proposals["acme/a"] = [proposal(1)]
                self.listing.run_pass()
                self.forge.errors["acme/a"] = [refusal(code, status)]
                self.listing.run_pass()
                a = self.answers()[A]
                self.assertEqual((a["state"], a["reason"], a["failures"]), ("unknown", "not_found", 0))
                self.assertNotIn("proposals", a)
                self.listing.run_pass()
                self.assertEqual(self.answers()[A]["state"], "listed")

    def test_a_rate_limit_refusal_changes_nothing_and_stops_the_pass_at_that_repository(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        self.forge.listed.clear()
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429)]
        self.clock.now += 600
        self.assertEqual(self.listing.run_pass(), self.clock.now + proposal_listing.HELD_RETRY_SECONDS)
        self.assertEqual([repo for repo, _, _ in self.forge.listed], ["acme/a"])
        a = self.answers()[A]
        self.assertEqual((a["state"], a["age"]), ("listed", 600))
        # The pass goes on from the repository it stopped at, and ends.
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual([repo for repo, _, _ in self.forge.listed], ["acme/a", "acme/a", "acme/b"])
        self.assertEqual(self.answers()[A]["age"], 0)

    def test_a_broker_hold_is_not_a_failure_and_names_its_retry_time(self):
        self.forge.errors["acme/a"] = [forge_budget.held(self.clock.now + 42)]
        self.assertEqual(self.listing.run_pass(), self.clock.now + 42)
        a = self.answers()[A]
        self.assertEqual((a["state"], a["reason"], a["failures"]), ("unknown", "never_listed", 0))

    def test_a_credential_that_cannot_name_itself_fails_the_refresh(self):
        self.forge.login = ""
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["failures"], 1)
        self.assertEqual(self.forge.listed, [])

    def test_the_login_is_asked_once_a_credential_not_once_a_repository(self):
        self.listing.run_pass()
        self.listing.run_pass()
        self.assertEqual(self.forge.whoami_calls, 1)

    def test_the_login_is_asked_again_for_a_second_credential_of_the_same_host(self):
        self.forge.quota_scope = lambda repo: repo.partition("/")[0]
        self.managed = [A, B, f"fake:{HOST}/other/c"]
        self.listing.run_pass()
        self.listing.run_pass()
        self.assertEqual(self.forge.whoami_calls, 2)

    def test_a_pull_request_closed_between_page_reads_hides_one_row_until_the_next_refresh(self):
        # A limit this test writes down, not a behaviour to keep: pages are
        # read by number with no snapshot, so when 1 closes after page 1 was
        # read, 3 moves onto page 1 and this refresh never sees it.
        self.forge.page_size = 2
        self.forge.proposals["acme/a"] = [proposal(n) for n in (1, 2, 3, 4)]
        reads = []

        def close_the_first_after_page_one(repo):
            reads.append(repo)
            if repo == "acme/a" and reads.count("acme/a") == 2:
                del self.forge.proposals["acme/a"][0]

        self.forge.on_list = close_the_first_after_page_one
        self.listing.run_pass()
        self.forge.on_list = None
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [1, 2, 4])
        self.listing.run_pass()
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [2, 3, 4])

    def test_a_credential_that_cannot_name_itself_is_asked_and_logged_once_a_pass(self):
        # Five repositories on one credential, two passes: one identity call
        # and one warning a pass, and every repository still answers read_failed.
        self.managed = [f"fake:{HOST}/acme/{name}" for name in "abcde"]
        self.forge.login = ""
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
            self.listing.run_pass()
            self.listing.run_pass()
        self.assertEqual(self.forge.whoami_calls, 2)
        self.assertEqual(len(logs.output), 2, logs.output)
        self.assertEqual(self.forge.listed, [])
        self.assertEqual(
            [(a["reason"], a["failures"]) for a in self.answers().values()],
            [("read_failed", 2)] * 5,
        )

    def test_a_credential_that_could_not_name_itself_is_asked_again(self):
        self.forge.login = ""
        self.listing.run_pass()
        self.forge.login = INSTALL
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["state"], "listed")


# The real Gitea adapter and its module, through the package surface.
GiteaForge = next(cls for cls in providers.AVAILABLE if cls.name == "gitea")
BitbucketDataCenterForge = next(cls for cls in providers.AVAILABLE if cls.name == "bitbucket-datacenter")
gitea_forge = sys.modules[GiteaForge.__module__]


def gitea_pull(number, login=INSTALL):
    return {
        "number": number,
        "state": "open",
        "user": {"login": login},
        "head": {"ref": f"agent/{number}", "repo": {"full_name": "acme/a"}},
        "labels": [],
        "updated_at": "2026-12-01T00:00:00Z",
    }


class ForgePage(list):
    """A forge page a test can watch: a plain list takes no weak reference."""


class PagedForge:
    """An adapter that asks the forge for each page once, as every adapter but Gitea's does."""

    name = "paged"
    page_size = 2

    def __init__(self, count):
        self.count = count
        self.kept_at_next_page: list[bool] = []
        self._last = None

    def proposal_list(self, api, repo, payload):
        if self._last is not None:
            gc.collect()
            self.kept_at_next_page.append(self._last() is not None)
        raw = api("GET", f"repos/{repo}/pulls", params={"page": payload["page"]})
        self._last = weakref.ref(raw)
        page = [{"number": item, "author": INSTALL} for item in raw]
        return {"proposals": page, "count": len(page), "truncated": len(page) >= self.page_size}


class ForgePagesOfAWalk(unittest.TestCase):
    """Which adapters `_list` keeps the forge pages of one walk for."""

    @staticmethod
    def api_for(forge):
        def api(method, path, params=None, **kwargs):
            start = (params["page"] - 1) * forge.page_size
            return ForgePage(range(start + 1, min(start + forge.page_size, forge.count) + 1))

        return api

    def test_a_forge_page_is_not_kept_once_it_is_translated_for_an_adapter_that_asks_each_page_once(self):
        forge = PagedForge(7)
        rows = ProposalListing._list(forge, self.api_for(forge), "acme/a", INSTALL)
        self.assertEqual([row["number"] for row in rows], list(range(1, 8)))
        self.assertEqual(forge.kept_at_next_page, [False, False, False])

    def test_the_forge_pages_are_kept_for_the_walk_of_an_adapter_that_says_it_reads_them_again(self):
        forge = PagedForge(7)
        forge.list_rereads_pages = True
        ProposalListing._list(forge, self.api_for(forge), "acme/a", INSTALL)
        self.assertEqual(forge.kept_at_next_page, [True, True, True])

    def test_only_the_gitea_adapter_says_it_reads_its_pages_again(self):
        self.assertTrue(GiteaForge.list_rereads_pages)
        self.assertFalse(providers.Forge.list_rereads_pages)
        for forge in providers.AVAILABLE:
            if forge is GiteaForge:
                continue
            with self.subTest(forge=forge.name):
                self.assertFalse(forge.list_rereads_pages)


class GiteaAdapterWalk(unittest.TestCase):
    """`_list` against the real Gitea adapter, whose listing reads from the first forge page for every page asked."""

    def walk(self, count):
        pulls = [gitea_pull(number) for number in range(1, count + 1)]
        calls = []

        def api(method, path, params=None, **kwargs):
            calls.append(params["page"])
            self.assertEqual((method, path), ("GET", "repos/acme/a/pulls"))
            start = (params["page"] - 1) * params["limit"]
            return pulls[start : start + params["limit"]]

        forge = GiteaForge("gitea.example", "/nonexistent")
        return ProposalListing._list(forge, api, "acme/a", INSTALL), calls

    def test_each_forge_page_is_asked_once_however_many_pages_the_walk_asks_for(self):
        rows, calls = self.walk(620)
        self.assertEqual([row["number"] for row in rows], list(range(1, 621)))
        self.assertEqual(calls, list(range(1, 15)))

    def test_the_most_the_adapter_reads_to_its_end_is_listed(self):
        most = gitea_forge.FORGE_PAGE_SIZE * (gitea_forge.MAX_LIST_PAGES - 1)
        rows, calls = self.walk(most)
        self.assertEqual(len(rows), most)
        self.assertEqual(len(calls), gitea_forge.MAX_LIST_PAGES)

    def test_a_repository_past_what_the_adapter_reads_is_unreadable_after_one_read_of_each_forge_page(self):
        for count in (
            gitea_forge.FORGE_PAGE_SIZE * (gitea_forge.MAX_LIST_PAGES - 1) + 1,
            gitea_forge.FORGE_PAGE_SIZE * gitea_forge.MAX_LIST_PAGES + 30,
        ):
            with self.subTest(open_proposals=count):
                asked = []
                pulls = [gitea_pull(number) for number in range(1, count + 1)]

                def api(method, path, params=None, **kwargs):
                    asked.append(params["page"])
                    start = (params["page"] - 1) * params["limit"]
                    return pulls[start : start + params["limit"]]

                forge = GiteaForge("gitea.example", "/nonexistent")
                with self.assertRaises(proposal_listing._TooManyOpen) as raised:
                    ProposalListing._list(forge, api, "acme/a", INSTALL)
                self.assertEqual(raised.exception.limit, gitea_forge.FORGE_PAGE_SIZE * gitea_forge.MAX_LIST_PAGES)
                self.assertEqual(asked, list(range(1, gitea_forge.MAX_LIST_PAGES + 1)))


GITEA_HOST = "gitea.example"
GITEA_A = f"gitea:{GITEA_HOST}/acme/a"


class TooManyOpen(unittest.TestCase):
    """A repository with more open pull requests than a refresh reads to their end says so, in its answer and in the log."""

    def setUp(self):
        self.clock = Clock()
        self.forge = GiteaForge(GITEA_HOST, "/nonexistent")
        self.pulls: list[dict] = []
        self.error: Exception | None = None
        case = self

        def api(method, path, params=None, **kwargs):
            if case.error is not None:
                raise case.error
            start = (params["page"] - 1) * params["limit"]
            return case.pulls[start : start + params["limit"]]

        transport = SimpleNamespace(api=api, whoami=lambda: INSTALL)
        registry = SimpleNamespace(resolve=lambda locator: (self.forge, str(locator).partition("/")[2]))
        self.listing = ProposalListing(
            registry=registry,
            transport_for=lambda forge, repo: transport,
            managed_repositories=lambda: [GITEA_A],
            clock=self.clock,
            monotonic=self.clock,
        )
        self.cap = gitea_forge.FORGE_PAGE_SIZE * gitea_forge.MAX_LIST_PAGES
        self.past = gitea_forge.FORGE_PAGE_SIZE * (gitea_forge.MAX_LIST_PAGES - 1) + 1

    def open_pulls(self, count):
        self.pulls = [gitea_pull(number) for number in range(1, count + 1)]

    def answer(self, **kwargs):
        (only,) = self.listing.read(**kwargs)["repositories"]
        return only

    def test_the_adapter_says_when_its_listing_stopped_at_the_page_cap(self):
        self.open_pulls(self.past)
        api = self.listing._transport_for(self.forge, "acme/a").api
        ask = lambda page: self.forge.proposal_list(api, "acme/a", {"state": "open", "limit": 100, "page": page})
        self.assertNotIn("listCap", ask(1))
        self.assertEqual(ask(10)["listCap"], self.cap)
        self.open_pulls(self.past - 1)
        self.assertNotIn("listCap", ask(10))

    def test_the_adapter_says_so_too_when_the_capped_walk_fills_the_caller_s_page(self):
        # At the cap exactly and past it, the last page the walk can reach is
        # a full one: the walk still stopped at its page cap.
        ask = lambda page: self.forge.proposal_list(
            self.listing._transport_for(self.forge, "acme/a").api, "acme/a", {"state": "open", "limit": 100, "page": page}
        )
        for count in (self.cap, self.cap + 30):
            with self.subTest(count=count):
                self.open_pulls(count)
                last = ask(10)
                self.assertEqual(len(last["proposals"]), 100)
                self.assertTrue(last["truncated"])
                self.assertEqual(last["listCap"], self.cap)
                self.assertNotIn("listCap", ask(9))

    def test_a_repository_past_the_adapter_s_cap_answers_too_many_open_and_logs_one_line(self):
        self.open_pulls(self.past)
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
            self.listing.run_pass()
            self.clock.now += 600
            self.listing.run_pass()
        self.assertEqual(
            logs.output,
            [
                f"WARNING:proposal_listing:proposal listing: {GITEA_A} has more open pull requests than the listing "
                f"can read to their end (its limit is {self.cap} or fewer, depending on the forge's page size), so the install's open proposals in it are not "
                "listed (reason=too_many_open); the other repositories are listed as before"
            ],
        )
        self.assertEqual(
            self.answer(),
            {
                "repository": GITEA_A,
                "path": "acme/a",
                "state": "unknown",
                "reason": "too_many_open",
                "limit": self.cap,
                "detail": "this repository has more open pull requests than the listing can read to their end "
                f"(its limit is {self.cap} or fewer, depending on the forge's page size), so the install's open proposals in it are not listed",
            },
        )

    def test_it_is_listed_again_and_says_so_once_the_forge_holds_fewer(self):
        self.open_pulls(self.past)
        self.listing.run_pass()
        self.open_pulls(3)
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(
            logs.output,
            [f"WARNING:proposal_listing:proposal listing: {GITEA_A} no longer has more open pull requests than the listing can read"],
        )
        again = self.answer()
        self.assertEqual(again["state"], "listed")
        self.assertNotIn("reason", again)
        self.assertNotIn("limit", again)

    def test_a_listing_kept_from_before_is_answered_until_it_is_too_old_and_then_says_why(self):
        self.open_pulls(3)
        self.listing.run_pass()
        self.open_pulls(self.past)
        self.clock.now += 600
        self.listing.run_pass()
        kept = self.answer()
        self.assertEqual((kept["state"], kept["age"], len(kept["proposals"])), ("listed", 600, 3))
        # The rows are frozen, and the answer says so beside them.
        self.assertEqual((kept["reason"], kept["limit"]), ("too_many_open", self.cap))
        self.assertEqual(
            kept["detail"],
            "this repository has more open pull requests than the listing can read to their end "
            f"(its limit is {self.cap} or fewer, depending on the forge's page size), so these rows are from the last listing before that and are not refreshed",
        )
        old = self.answer(max_age=300)
        self.assertEqual((old["state"], old["reason"], old["limit"]), ("unknown", "too_many_open", self.cap))
        self.assertNotIn("proposals", old)

    def test_rows_no_refresh_replaces_give_the_readings_sweep_no_signal(self):
        self.open_pulls(3)
        self.listing.run_pass()
        self.assertIsNotNone(self.listing.signal(GITEA_A, 3600.0))
        self.open_pulls(self.past)
        self.listing.run_pass()
        self.assertIsNone(self.listing.signal(GITEA_A, 3600.0))

    def test_an_ordinary_failure_is_not_too_many_open(self):
        self.open_pulls(3)
        self.error = refusal("FORGE_UNAVAILABLE", 503)
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("was not refreshed", logs.output[0])
        self.assertNotIn("too_many_open", logs.output[0])
        self.assertEqual(
            self.answer(),
            {
                "repository": GITEA_A,
                "path": "acme/a",
                "state": "unknown",
                "reason": "read_failed",
                "failures": 1,
                "detail": proposal_listing.READ_FAILED_DETAIL % 1,
            },
        )

    def test_it_is_not_counted_as_a_failed_refresh(self):
        self.open_pulls(3)
        self.error = refusal("FORGE_UNAVAILABLE", 503)
        self.listing.run_pass()
        self.error = None
        self.open_pulls(self.past)
        self.listing.run_pass()
        self.assertEqual(self.listing._entries[GITEA_A].failures, 0)

    def test_it_never_counts_as_holding_none(self):
        self.error = refusal("FORGE_UNAVAILABLE", 503)
        for _ in range(proposal_listing.NONE_FAILED_REFRESHES):
            self.listing.run_pass()
        self.assertEqual([item["reason"] for item in self.listing.read()["countedNone"]], ["failed_refreshes"])
        self.error = None
        self.open_pulls(self.past)
        self.listing.run_pass()
        self.assertEqual(self.listing.read()["countedNone"], [])
        self.assertEqual(self.answer()["reason"], "too_many_open")
        self.error = refusal("FORGE_UNAVAILABLE", 503)
        for _ in range(proposal_listing.NONE_FAILED_REFRESHES):
            self.listing.run_pass()
        self.assertEqual(self.listing.read()["countedNone"], [])
        self.assertEqual(self.answer()["reason"], "too_many_open")

    def test_it_is_a_forge_that_answered_whatever_the_refresh_before_met(self):
        self.open_pulls(self.past)
        self.error = refusal("FORGE_UNAUTHENTICATED", 401)
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING"):
            self.listing.run_pass()
        self.assertEqual(self.listing.connection(GITEA_A)[0], "unauthorized")
        self.error = None
        self.clock.now += 600
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING"):
            self.listing.run_pass()
        self.assertEqual(self.answer()["reason"], "too_many_open")
        self.assertEqual(self.listing.connection(GITEA_A), ("ok", self.clock.now))


class WalkOwnCap(ListingCase):
    def test_a_listing_longer_than_the_walk_s_own_pages_is_too_many_open(self):
        self.forge.page_size = 1
        self.forge.proposals["acme/a"] = [proposal(n) for n in range(1, proposal_listing.LISTING_MAX_PAGES + 2)]
        self.listing.run_pass()
        a = self.answers()[A]
        self.assertEqual(
            (a["state"], a["reason"], a["limit"]),
            ("unknown", "too_many_open", proposal_listing.LISTING_MAX_PAGES * providers.MAX_PAGE_SIZE),
        )


class ReadInterface(ListingCase):
    def test_a_repository_never_listed_is_unknown(self):
        answer = self.listing.read()
        self.assertEqual(answer["interval"], proposal_listing.LISTING_INTERVAL_SECONDS)
        self.assertEqual(
            answer["repositories"],
            [
                {"repository": A, "path": "acme/a", "state": "unknown", "reason": "never_listed", "failures": 0, "detail": proposal_listing.NEVER_LISTED_DETAIL},
                {"repository": B, "path": "acme/b", "state": "unknown", "reason": "never_listed", "failures": 0, "detail": proposal_listing.NEVER_LISTED_DETAIL},
            ],
        )

    def test_every_answer_carries_the_path_the_forge_parses_the_key_to(self):
        """The key is the registration as it was written; `path` is the forge's own name for
        the repository, casefolded, which is what its rows carry as `sourceRepo`."""
        bitbucket = BitbucketDataCenterForge(BITBUCKET_HOST, "/nonexistent")
        keys = {
            f"bitbucket-datacenter:{BITBUCKET_HOST}/projects/plat/repos/apps": "plat/apps",
            f"bitbucket-datacenter:{BITBUCKET_HOST}/scm/PLAT/apps": "plat/apps",
            f"bitbucket-datacenter:{BITBUCKET_HOST}/plat/tools": "plat/tools",
        }
        listing = ProposalListing(
            registry=SimpleNamespace(resolve=lambda locator: (bitbucket, bitbucket.parse(str(locator)))),
            transport_for=lambda forge, repo: FakeTransport(self.forge),
            managed_repositories=lambda: list(keys),
            clock=self.clock,
            monotonic=self.clock,
        )
        answers = {item["repository"]: item for item in listing.read()["repositories"]}
        self.assertEqual(keys, {key: item["path"] for key, item in answers.items()})
        self.assertEqual({"unknown"}, {item["state"] for item in answers.values()})

    def test_a_listed_and_a_refused_repository_carry_the_path_and_a_key_no_forge_serves_carries_none(self):
        self.managed = [A, B, "fake:elsewhere.example/acme/z"]
        self.forge.errors["acme/b"] = [refusal("FORGE_NOT_FOUND", 404)]
        self.listing.run_pass()
        answers = self.answers()
        self.assertEqual(("listed", "acme/a"), (answers[A]["state"], answers[A]["path"]))
        self.assertEqual(("none", "acme/b"), (answers[B]["state"], answers[B]["path"]))
        self.assertNotIn("path", answers["fake:elsewhere.example/acme/z"])

    def test_each_repository_carries_its_own_read_time(self):
        self.forge.errors["acme/b"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.listing.run_pass()
        self.clock.now += 100
        self.listing.run_pass()
        self.clock.now += 5
        answers = self.answers()
        self.assertEqual(answers[A]["age"], 5)
        self.assertEqual(answers[B]["age"], 5)
        self.forge.errors["acme/b"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.clock.now += 600
        self.listing.run_pass()
        answers = self.answers()
        self.assertEqual((answers[A]["age"], answers[B]["age"]), (0, 605))

    def test_a_listing_older_than_the_stated_age_is_unknown_and_carries_no_rows(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        self.clock.now += 900
        self.assertEqual(self.answers(max_age=900)[A]["state"], "listed")
        old = self.answers(max_age=899)[A]
        self.assertEqual((old["state"], old["reason"], old["age"]), ("unknown", "too_old", 900))
        self.assertNotIn("proposals", old)
        self.assertEqual(self.answers()[A]["state"], "listed")

    def test_one_repository_is_answered_by_its_scope(self):
        self.listing.run_pass()
        answer = self.listing.read(scope=ProposalListing.scope(self.forge, "Acme/B"))
        self.assertEqual([item["repository"] for item in answer["repositories"]], [B])
        self.assertEqual(self.listing.read(scope=(HOST, "acme/zzz"))["repositories"], [])

    def test_a_repository_that_left_the_managed_list_is_not_answered_and_is_dropped(self):
        self.listing.run_pass()
        self.managed = [A]
        self.assertEqual(list(self.answers()), [A])
        self.listing.run_pass()
        self.managed = [A, B]
        self.assertEqual(self.answers()[B]["state"], "unknown")

    def test_an_unreadable_managed_list_is_refused_not_answered_empty(self):
        def unreadable():
            raise OSError("mount gone")

        self.listing._managed = unreadable
        with self.assertRaises(WorkspaceError) as caught:
            self.listing.read()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.fields["code"], "MANAGED_REPOSITORIES_UNAVAILABLE")
        self.assertIsNone(self.listing.run_pass())

    def test_a_proposal_the_broker_opened_is_added_at_once(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        self.clock.now += 30
        self.listing.opened(self.forge, "acme/a", proposal(9, source="incident/y"))
        self.listing.opened(self.forge, "acme/a", proposal(9, source="incident/y"))
        a = self.answers()[A]
        self.assertEqual([row["number"] for row in a["proposals"]], [1, 9])
        self.assertEqual(a["age"], 30)

    def test_a_proposal_opened_while_its_repository_is_refreshed_survives_the_store(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        # The forge is asked, and only then is 9 opened: the list being read does not hold it.
        self.forge.on_list = lambda repo: repo == "acme/a" and self.listing.opened(self.forge, "acme/a", proposal(9))
        self.listing.run_pass()
        self.forge.on_list = None
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [1, 9])
        # The next refresh reads the forge's own list again: nothing is carried past one store.
        self.listing.run_pass()
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [1])

    def test_a_proposal_opened_during_a_repository_s_first_refresh_is_in_the_stored_list_once(self):
        self.forge.proposals["acme/a"] = [proposal(1), proposal(9)]
        self.forge.on_list = lambda repo: repo == "acme/a" and self.listing.opened(self.forge, "acme/a", proposal(9))
        self.listing.run_pass()
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [1, 9])

    def test_a_proposal_opened_during_a_refresh_that_fails_is_not_carried_to_the_next(self):
        self.forge.errors["acme/a"] = [RuntimeError("down")]
        self.forge.on_list = lambda repo: repo == "acme/a" and self.listing.opened(self.forge, "acme/a", proposal(9))
        self.listing.run_pass()
        self.forge.on_list = None
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["proposals"], [])

    def test_a_draft_proposal_reads_the_same_opened_as_listed_by_the_forge(self):
        # A row keeps nothing that says draft, so a draft the broker noted at
        # once and the same draft read from the forge are one and the same row.
        draft = {**proposal(9, source="incident/y"), "draft": True}
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        self.listing.opened(self.forge, "acme/a", draft)
        noted = self.answers()[A]["proposals"][-1]
        self.forge.proposals["acme/a"] = [proposal(1), draft]
        self.listing.run_pass()
        listed = self.answers()[A]["proposals"]
        self.assertEqual([row["number"] for row in listed], [1, 9])
        self.assertEqual(noted, listed[-1])
        self.assertNotIn("draft", noted)

    def test_a_proposal_opened_in_a_repository_with_no_listing_waits_for_its_refresh(self):
        self.listing.opened(self.forge, "acme/a", proposal(9))
        self.assertEqual(self.answers()[A]["state"], "unknown")

    def test_a_caller_cannot_change_the_kept_rows(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        self.answers()[A]["proposals"][0]["number"] = 99
        self.assertEqual(self.answers()[A]["proposals"][0]["number"], 1)


# How long the simulated clock runs before a held pass is called stuck.
HELD_WALK_LIMIT_SECONDS = 6 * 3600.0


class ReadingsSignal(ListingCase):
    """What the readings sweep compares between two sweeps (`ProposalListing.signal`)."""

    MAX_AGE = 3600.0

    def signal(self, key=A):
        return self.listing.signal(key, self.MAX_AGE)

    def test_it_is_the_number_and_update_time_of_every_kept_row(self):
        self.forge.proposals["acme/a"] = [proposal(1), proposal(2, updated="2026-12-02T00:00:00Z"), proposal(3, author="alice")]
        self.listing.run_pass()
        self.assertEqual(self.signal().rows, frozenset({(1, "2026-12-01T00:00:00Z"), (2, "2026-12-02T00:00:00Z")}))
        self.assertEqual(self.signal(B).rows, frozenset())

    def test_it_moves_when_a_proposal_appears_leaves_or_has_a_newer_update_time(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        before = self.signal()
        self.listing.run_pass()
        self.assertEqual(self.signal(), before, "an unchanged listing moved the signal")
        for what, rows in (
            ("appeared", [proposal(1), proposal(2)]),
            ("left", []),
            ("updated", [proposal(1, updated="2026-12-03T00:00:00Z")]),
        ):
            with self.subTest(what):
                # Each from the one proposal as first listed, so an earlier
                # case's change is not what moves this one.
                self.forge.proposals["acme/a"] = [proposal(1)]
                self.listing.run_pass()
                before = self.signal()
                self.forge.proposals["acme/a"] = rows
                self.listing.run_pass()
                after = self.signal()
                self.assertNotEqual(after.rows, before.rows)
                self.assertEqual(after.changes, before.changes + 1)

    def test_a_label_alone_does_not_move_it(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        before = self.signal()
        self.forge.proposals["acme/a"] = [proposal(1, labels=("risk:high",))]
        self.listing.run_pass()
        self.assertEqual(self.signal(), before)

    def test_a_proposal_the_broker_opened_moves_it_at_once(self):
        self.listing.run_pass()
        before = self.signal()
        self.listing.opened(self.forge, "acme/a", proposal(7))
        self.assertNotEqual(self.signal(), before)

    def test_a_proposal_opened_and_gone_again_by_the_next_refresh_still_moves_it(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        before = self.signal()
        self.listing.opened(self.forge, "acme/a", proposal(7))
        # Merged before the refresh: the forge's open list is as it was.
        self.listing.run_pass()

        after = self.signal()
        self.assertEqual(after.rows, before.rows)
        self.assertNotEqual(after, before, "a proposal that came and went between two reads left no trace")
        self.listing.run_pass()
        self.assertEqual(self.signal(), after, "an unchanged refresh moved the signal")

    def test_a_proposal_opened_during_a_refresh_and_gone_by_the_next_still_moves_it(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        before = self.signal()
        self.forge.on_list = lambda repo: repo == "acme/a" and self.listing.opened(self.forge, "acme/a", proposal(7))
        self.listing.run_pass()
        self.forge.on_list = None
        self.listing.run_pass()

        self.assertEqual(self.signal().rows, before.rows)
        self.assertNotEqual(self.signal(), before)

    def test_a_repository_with_no_rows_gives_none(self):
        self.assertIsNone(self.signal(), "not listed yet")
        self.assertIsNone(self.signal("fake:forge.example/acme/unmanaged"))
        self.forge.errors["acme/a"] = [refusal("FORGE_NOT_FOUND", 404)]
        self.listing.run_pass()
        self.assertIsNone(self.signal(), "refused by the forge")

    def test_rows_older_than_the_age_asked_give_none(self):
        self.listing.run_pass()
        self.clock.now += self.MAX_AGE
        self.assertIsNotNone(self.signal())
        self.clock.now += 1
        self.assertIsNone(self.signal())

    def test_rows_kept_through_a_failed_refresh_give_none_until_one_stores_its_list(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        before = self.signal()
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["state"], "listed")
        self.assertIsNone(self.signal())
        self.assertIsNotNone(self.signal(B), "one repository's failure took another's signal")
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual(self.signal(), before)

    def test_a_held_refresh_leaves_the_signal_as_it_was(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.listing.run_pass()
        before = self.signal()
        self.forge.errors["acme/a"] = [forge_budget.held(self.clock.now + 60)]
        self.clock.now += 600
        self.assertIsNotNone(self.listing.run_pass())
        self.assertEqual(self.signal(), before)


class ReadingsConnection(ListingCase):
    """What the readings sweep takes as a repository's connection to its forge (`ProposalListing.connection`)."""

    def test_no_refresh_has_ended_for_a_repository_and_it_says_nothing(self):
        self.assertIsNone(self.listing.connection(A))

    def test_a_stored_listing_is_a_connection_that_works_as_of_the_refresh(self):
        self.listing.run_pass()
        self.assertEqual(self.listing.connection(A), ("ok", self.clock.now))

    def test_a_refusal_is_the_state_the_sweep_would_give_the_same_error(self):
        cases = (
            ("FORGE_NOT_FOUND", 404, "not_found"),
            ("FORGE_FORBIDDEN", 403, "unauthorized"),
            ("FORGE_UNAUTHENTICATED", 401, "unauthorized"),
            ("FORGE_CREDENTIAL_UNAVAILABLE", 503, "unauthorized"),
            ("FORGE_UNAVAILABLE", 502, "unreachable"),
        )
        for code, status, state in cases:
            with self.subTest(code=code):
                self.listing = self.make()
                self.listing.run_pass()
                error = refusal(code, status)
                self.assertEqual(vcs_readings.connection_state(error), state)
                self.forge.errors["acme/a"] = [error]
                self.clock.now += 600
                self.listing.run_pass()
                self.assertEqual(self.listing.connection(A), (state, self.clock.now))
                self.assertEqual(self.listing.connection(B), ("ok", self.clock.now))

    def test_the_next_refresh_that_stores_its_list_clears_it(self):
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAUTHENTICATED", 401)]
        self.listing.run_pass()
        self.assertEqual(self.listing.connection(A)[0], "unauthorized")
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual(self.listing.connection(A), ("ok", self.clock.now))

    def test_a_rate_limit_refusal_and_a_hold_leave_it_as_it_was(self):
        for error in (refusal("FORGE_RATE_LIMITED", 429), forge_budget.held(START + 5000)):
            with self.subTest(held=forge_budget.held_by_broker(error)):
                self.clock.now = START
                self.listing = self.make()
                self.assertIsNotNone(self._stopped(error))
                self.assertIsNone(self.listing.connection(A), "never refreshed")
                self.listing.run_pass()
                before = self.listing.connection(A)
                self.clock.now += 600
                self.assertIsNotNone(self._stopped(error))
                self.assertEqual(self.listing.connection(A), before)

    def _stopped(self, error):
        self.forge.errors["acme/a"] = [error]
        return self.listing.run_pass()

    def test_an_answer_that_cannot_be_read_is_a_forge_that_answered(self):
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAUTHENTICATED", 401)]
        self.listing.run_pass()
        self.forge.ignores_page = True
        self.forge.proposals["acme/a"] = [proposal(n) for n in range(1, 101)]
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual(self.listing.connection(A), ("ok", self.clock.now))

    def test_too_many_open_is_a_forge_that_answered(self):
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAUTHENTICATED", 401)]
        self.listing.run_pass()
        self.forge.page_size = 1
        self.forge.proposals["acme/a"] = [proposal(n) for n in range(1, proposal_listing.LISTING_MAX_PAGES + 2)]
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual(self.answers()[A]["reason"], "too_many_open")
        self.assertEqual(self.listing.connection(A), ("ok", self.clock.now))

    def test_a_credential_that_cannot_name_itself_leaves_it_as_it_was(self):
        self.forge.login = ""
        self.listing.run_pass()
        self.assertIsNone(self.listing.connection(A))

    def test_a_repository_that_left_the_managed_list_says_nothing(self):
        self.listing.run_pass()
        self.managed.remove(A)
        self.listing.run_pass()
        self.assertIsNone(self.listing.connection(A))


class PagingForge:
    """A forge whose listing sends one counted forge call a page, as a real adapter does."""

    name = "fake"
    hosts = (HOST,)

    def __init__(self):
        self.proposals: dict[str, list[dict]] = {}
        self.sent: list[tuple[str, int]] = []

    def whoami(self, api):
        return INSTALL

    def proposal_list(self, api, repo, payload):
        page = api("GET", "pulls", params={"repo": repo, "page": payload["page"]})
        return {"proposals": page, "count": len(page), "truncated": len(page) >= 100}


class PagingTransport:
    def __init__(self, forge):
        self.forge = forge

    def api(self, method, path, **kwargs):
        repo, page = kwargs["params"]["repo"], kwargs["params"]["page"]
        self.forge.sent.append((repo, page))
        return self.forge.proposals.get(repo, [])[(page - 1) * 100 : page * 100]

    def whoami(self):
        return INSTALL

    def quota(self):
        return None


class HeldWalk(unittest.TestCase):
    """A walk the budget holds between two pages goes on from the page it stopped at."""

    def setUp(self):
        self.clock = Clock()
        self.forge = PagingForge()
        self.managed = [A, B]
        self.budget = ForgeBudget(clock=self.clock, calls_per_window=5000, monotonic=self.clock)
        self.listing = ProposalListing(
            registry=FakeRegistry(self.forge),
            transport_for=lambda forge, repo: forge_budget.metered(self.budget, PagingTransport(forge), forge, repo),
            managed_repositories=lambda: list(self.managed),
            budget=self.budget,
            clock=self.clock,
            monotonic=self.clock,
        )
        self.forge.proposals["acme/b"] = [proposal(1, author=INSTALL)]

    def pages(self, count):
        """`count` forge pages of open proposals in acme/a, the last one half full."""
        self.forge.proposals["acme/a"] = [proposal(n, author=INSTALL) for n in range(1, (count - 1) * 100 + 51)]

    def spend(self, *jobs):
        key = forge_budget.quota_key(self.forge, "acme/a")
        for job in jobs:
            with self.budget.named(job):
                while True:
                    try:
                        self.budget.admit(key, "fake")
                    except WorkspaceError:
                        break

    def run_to_the_end(self, *busy):
        """Run the pass, waiting out each hold; True when it reached its end."""
        self.spend(forge_budget.JOB_PROPOSAL_LISTING)
        start = self.clock.now
        while self.clock.now - start < HELD_WALK_LIMIT_SECONDS:
            self.spend(*busy)
            retry_at = self.listing.run_pass()
            if retry_at is None:
                return True
            self.clock.now += self.listing._wait(retry_at)
        return False

    def sent(self, repo):
        return [page for name, page in self.forge.sent if name == repo]

    def hold_after_the_first_page(self):
        """Run the pass until acme/a's first page is read and its second is held; the hold's retry time."""
        self.spend(forge_budget.JOB_PROPOSAL_LISTING)
        while True:
            retry_at = self.listing.run_pass()
            self.assertIsNotNone(retry_at)
            if self.sent("acme/a"):
                return retry_at
            self.clock.now += self.listing._wait(retry_at)

    def test_a_two_page_walk_held_after_its_first_page_ends_and_the_next_repository_is_listed(self):
        self.pages(2)
        others = (
            forge_budget.JOB_ISSUE_POLL,
            forge_budget.JOB_CONVERSATION_SWEEP,
            forge_budget.JOB_REVISION_CHECK,
            forge_budget.JOB_READINGS_SWEEP,
        )
        self.assertTrue(self.run_to_the_end(*others))
        self.assertEqual(self.sent("acme/a"), [1, 2])
        self.assertEqual(self.sent("acme/b"), [1])
        answers = {item["repository"]: item for item in self.listing.read()["repositories"]}
        self.assertEqual(len(answers[A]["proposals"]), 150)
        self.assertEqual(answers[B]["state"], "listed")

    def test_an_eight_page_walk_ends_in_eight_forge_calls_one_an_earned_call(self):
        self.pages(8)
        self.assertTrue(self.run_to_the_end())
        self.assertEqual(self.sent("acme/a"), [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(self.sent("acme/b"), [1])
        answers = {item["repository"]: item for item in self.listing.read()["repositories"]}
        self.assertEqual(len(answers[A]["proposals"]), 750)

    def test_a_held_walk_s_listing_carries_the_time_the_walk_began(self):
        self.pages(3)
        began = self.clock.now
        self.assertTrue(self.run_to_the_end())
        self.assertGreater(self.clock.now, began)
        a = {item["repository"]: item for item in self.listing.read()["repositories"]}[A]
        self.assertEqual(a["readAt"], proposal_listing._stamp(began))
        self.assertEqual(a["age"], int(self.clock.now - began))

    def test_the_walk_s_page_cap_counts_the_pages_read_before_a_hold(self):
        progress = proposal_listing._Progress(A, START, START)
        forge = FakeForge()
        forge.proposals["acme/a"] = [proposal(n, author=INSTALL) for n in range(1, 100 * 100 + 2)]
        forge.errors["acme/a"] = []
        api = lambda *args, **kwargs: None

        # Held before page 61: sixty pages are read, then the walk goes on.
        original = forge.proposal_list

        def held_once(api, repo, payload):
            if payload["page"] == 61 and not forge.errors["acme/a"]:
                forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429)]
            return original(api, repo, payload)

        forge.proposal_list = held_once
        with self.assertRaises(WorkspaceError):
            ProposalListing._list(forge, api, "acme/a", INSTALL, progress)
        self.assertEqual(progress.page, 61)
        forge.proposal_list = original
        with self.assertRaises(proposal_listing._TooManyOpen):
            ProposalListing._list(forge, api, "acme/a", INSTALL, progress)
        self.assertEqual(max(page for _, page, _ in forge.listed), proposal_listing.LISTING_MAX_PAGES)

    def test_a_proposal_the_broker_opened_during_the_hold_is_in_the_stored_list(self):
        self.pages(2)
        retry_at = self.hold_after_the_first_page()
        self.assertEqual(self.sent("acme/a"), [1])
        self.listing.opened(self.forge, "acme/a", proposal(9001, author=INSTALL))
        self.clock.now += self.listing._wait(retry_at)
        while (retry_at := self.listing.run_pass()) is not None:
            self.clock.now += self.listing._wait(retry_at)
        a = {item["repository"]: item for item in self.listing.read()["repositories"]}[A]
        self.assertIn(9001, [row["number"] for row in a["proposals"]])
        self.assertEqual(len(a["proposals"]), 151)

    def test_the_kept_pages_go_when_the_walk_fails_and_when_the_pass_is_abandoned(self):
        self.pages(2)
        self.hold_after_the_first_page()
        self.assertEqual(self.listing._progress.page, 2)
        self.listing._drop_progress()
        self.assertIsNone(self.listing._progress)
        self.assertIsNone(self.listing._entries[A].opened)
        # A failure after a hold keeps nothing either.
        self.listing._pending = None
        self.forge.sent.clear()
        retry_at = self.hold_after_the_first_page()
        self.assertEqual(self.listing._progress.page, 2)
        self.forge.proposals["acme/a"] = [proposal(n, author=INSTALL) for n in range(1, 101)] + [{"number": "not a number"}]
        self.clock.now += self.listing._wait(retry_at)
        while (retry_at := self.listing.run_pass()) is not None:
            self.clock.now += self.listing._wait(retry_at)
        self.assertIsNone(self.listing._progress)
        self.assertIsNone(self.listing._entries[A].opened)


class HeldPassAndTheManagedList(ListingCase):
    def test_a_repository_that_left_the_managed_list_during_the_hold_is_not_read(self):
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429)]
        retry_at = self.listing.run_pass()
        self.managed = [A]
        self.clock.now += self.listing._wait(retry_at)
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual([repo for repo, _, _ in self.forge.listed], ["acme/a", "acme/a"])
        self.assertEqual(sorted(self.listing._entries), [A])

    def test_the_held_repository_itself_leaving_the_list_drops_its_kept_pages(self):
        self.forge.page_size = 1
        self.forge.proposals["acme/a"] = [proposal(1), proposal(2)]
        self.forge.on_list = self.hold_page_two
        retry_at = self.listing.run_pass()
        self.assertEqual(self.listing._progress.page, 2)
        self.managed = [B]
        self.clock.now += self.listing._wait(retry_at)
        self.assertIsNone(self.listing.run_pass())
        self.assertIsNone(self.listing._progress)
        self.assertEqual([repo for repo, _, _ in self.forge.listed], ["acme/a", "acme/a", "acme/b"])
        self.assertEqual(sorted(self.listing._entries), [B])

    def hold_page_two(self, repo):
        if repo == "acme/a" and self.forge.listed[-1][1] == 2:
            self.forge.on_list = None
            raise refusal("FORGE_RATE_LIMITED", 429)

    def test_a_held_pass_reads_nothing_while_the_managed_list_is_unreadable(self):
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429)]
        retry_at = self.listing.run_pass()
        self.clock.now += self.listing._wait(retry_at)
        readable = self.listing._managed

        def unreadable():
            raise RuntimeError("the list cannot be read")

        self.listing._managed = unreadable
        self.assertEqual(self.listing.run_pass(), self.clock.now + proposal_listing.HELD_RETRY_SECONDS)
        self.assertEqual(len(self.forge.listed), 1)
        self.listing._managed = readable
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual([repo for repo, _, _ in self.forge.listed], ["acme/a", "acme/a", "acme/b"])


class UntimedRefusals(ListingCase):
    def test_refusals_in_a_row_that_name_no_time_wait_longer_each_time_up_to_the_longest_hold(self):
        self.managed = [A]
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429) for _ in range(9)]
        waits = []
        for _ in range(9):
            retry_at = self.listing.run_pass()
            waits.append(retry_at - self.clock.now)
            # The timer keeps the whole wait, past its own interval.
            self.assertEqual(self.listing._wait(retry_at), waits[-1])
            self.clock.now = retry_at
        self.assertEqual(waits, [60.0, 120.0, 240.0, 480.0, 960.0, 1920.0, 3600.0, 3600.0, 3600.0])

    def test_the_wait_starts_again_once_a_refresh_ends_another_way(self):
        self.managed = [A]
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429) for _ in range(3)]
        for _ in range(3):
            self.clock.now = self.listing.run_pass()
        self.assertIsNone(self.listing.run_pass())
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429)]
        self.clock.now += 600
        self.assertEqual(self.listing.run_pass() - self.clock.now, proposal_listing.HELD_RETRY_SECONDS)


class FirstPassAfterStart(ListingCase):
    def setUp(self):
        super().setUp()
        self.listing = self.make(ForgeBudget(self.clock, calls_per_window=5000, monotonic=self.clock))

    def report(self, remaining):
        for key in (A, B):
            path = key.split("/", 1)[1]
            self.budget.observe(
                forge_budget.quota_key(self.forge, path),
                "fake",
                SimpleNamespace(limit=5000, remaining=remaining, reset_at=self.clock.now + 3600),
            )

    def jobs(self):
        return [job for _, _, job in self.forge.listed]

    def test_the_first_refresh_is_priority_1_while_the_forge_reports_more_than_the_reserve(self):
        self.report(remaining=4000)
        self.listing.run_pass()
        self.assertEqual(self.jobs(), ["", ""])
        self.forge.listed.clear()
        self.listing.run_pass()
        self.assertEqual(self.jobs(), ["proposal-listing", "proposal-listing"])

    def test_the_first_refresh_is_the_listing_s_own_job_at_the_reserve_or_with_no_reading(self):
        self.listing.run_pass()
        self.assertEqual(self.jobs(), ["proposal-listing", "proposal-listing"])
        self.listing = self.make(self.budget)
        self.forge.listed.clear()
        self.report(remaining=forge_budget.reserve(5000))
        self.listing.run_pass()
        self.assertEqual(self.jobs(), ["proposal-listing", "proposal-listing"])

    def test_a_first_refresh_that_was_held_is_still_the_first(self):
        self.report(remaining=4000)
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429)]
        self.listing.run_pass()
        self.listing.run_pass()
        self.assertEqual(self.jobs(), ["", "", ""])

    def test_a_first_refresh_the_forge_refused_waits_as_long_as_the_forge_asked(self):
        # The budget never holds priority 1, so nothing but the pass's own wait
        # keeps a first refresh from asking again before the forge's time is up.
        self.managed = [A]
        asked = []

        class Refusing(FakeTransport):
            def __init__(self, forge, wait):
                super().__init__(forge)
                self.wait = wait
                self.api = self.refuse

            def refuse(self, *args, **kwargs):
                asked.append(self.forge.budget.current_job())
                raise refusal("FORGE_RATE_LIMITED", 429)

            def quota(self):
                return None

            def retry_after(self):
                return self.wait

        self.forge.proposal_list = lambda api, repo, payload: api("GET", "/pulls")
        for wait, expected in (
            (FORGE_WAIT_SECONDS, FORGE_WAIT_SECONDS),
            (None, proposal_listing.HELD_RETRY_SECONDS),
            (proposal_listing.HELD_RETRY_SECONDS / 2, proposal_listing.HELD_RETRY_SECONDS),
            (forge_budget.MAX_HOLD_SECONDS * 2, forge_budget.MAX_HOLD_SECONDS),
        ):
            with self.subTest(wait=wait):
                self.report(remaining=4000)
                listing = ProposalListing(
                    registry=FakeRegistry(self.forge),
                    transport_for=lambda forge, repo, wait=wait: forge_budget.metered(
                        self.budget, Refusing(forge, wait), forge, repo
                    ),
                    managed_repositories=lambda: list(self.managed),
                    budget=self.budget,
                    clock=self.clock,
                    monotonic=self.clock,
                )
                asked.clear()
                self.assertEqual(listing.run_pass(), self.clock.now + expected)
                # It was sent at priority 1: the budget did not hold it.
                self.assertEqual(asked, [forge_budget.JOB_NONE])
                self.clock.now += forge_budget.MAX_HOLD_SECONDS + 1

    def test_the_loop_does_not_ask_the_forge_again_before_a_wait_longer_than_the_interval_is_up(self):
        self.managed = [A]
        asked_at = []
        listing = self.listing
        clock = self.clock

        class Refusing(FakeTransport):
            def __init__(self, forge):
                super().__init__(forge)
                self.api = self.answer

            def answer(self, *args, **kwargs):
                asked_at.append(clock.now - START)
                if clock.now - START < LONG_FORGE_WAIT_SECONDS:
                    raise refusal("FORGE_RATE_LIMITED", 429)
                return {"proposals": [], "count": 0, "truncated": False}

            def retry_after(self):
                return LONG_FORGE_WAIT_SECONDS

        class Waits:
            """The loop's stop event on the test clock: a wait moves the clock, and the loop ends once a pass stored."""

            def is_set(self):
                return listing.read()["repositories"][0]["state"] == "listed"

            def wait(self, seconds):
                clock.now += seconds

        listing._transport_for = lambda forge, repo: Refusing(forge)
        self.forge.proposal_list = lambda api, repo, payload: api("GET", "/pulls")
        listing._stop = Waits()
        listing._loop()
        self.assertEqual(asked_at, [0, LONG_FORGE_WAIT_SECONDS])

    def test_a_repository_that_failed_once_is_no_longer_on_its_first_refresh(self):
        self.report(remaining=4000)
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.listing.run_pass()
        self.forge.listed.clear()
        self.listing.run_pass()
        self.assertEqual(self.jobs(), ["proposal-listing", "proposal-listing"])


class CountsAsNone(ListingCase):
    def setUp(self):
        super().setUp()
        # Seven managed repositories: up to three may answer `none`.
        self.managed = [f"fake:{HOST}/acme/{name}" for name in "abcdefg"]

    def refuse(self, name, code="FORGE_NOT_FOUND", status=404, times=1):
        self.forge.errors.setdefault(f"acme/{name}", []).extend(refusal(code, status) for _ in range(times))

    def test_the_bound_is_a_tenth_with_a_floor_of_three_and_never_as_many_as_half(self):
        expected = {0: 0, 1: 0, 2: 0, 3: 1, 4: 1, 5: 2, 6: 2, 7: 3, 39: 3, 40: 4, 64: 6, 800: 80}
        self.assertEqual(expected, {count: proposal_listing.none_bound(count) for count in expected})

    def test_a_repository_the_forge_refuses_counts_as_none_at_once(self):
        self.refuse("a")
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(1, len(logs.output))
        self.assertIn(f"{A} is now counted at its last known open proposals (0) reason=not_found", logs.output[0])
        answer = self.listing.read()
        a = answer["repositories"][0]
        self.assertEqual(
            {"repository": A, "path": "acme/a", "state": "none", "reason": "not_found", "since": "2027-01-15T08:00:00Z", "proposals": []}, a
        )
        self.assertEqual([{"repository": A, "reason": "not_found", "since": "2027-01-15T08:00:00Z"}], answer["countedNone"])
        self.assertEqual((3, False), (answer["noneBound"], answer["noneBoundExceeded"]))
        self.assertEqual({"not_found": 1, "failed_refreshes": 0}, self.listing.counted_none())

    def test_a_repository_never_listed_counts_as_none_after_three_failed_refreshes_in_a_row(self):
        self.refuse("a", "FORGE_UNAVAILABLE", 503, times=3)
        for _ in range(2):
            self.listing.run_pass()
        self.assertEqual("unknown", self.answers()[A]["state"])
        self.clock.now += 600
        self.listing.run_pass()
        a = self.answers()[A]
        self.assertEqual(("none", "failed_refreshes", "2027-01-15T08:10:00Z"), (a["state"], a["reason"], a["since"]))
        self.assertEqual({"not_found": 0, "failed_refreshes": 1}, self.listing.counted_none())

    def test_a_rate_limit_refusal_or_a_hold_between_failures_does_not_count(self):
        self.forge.errors["acme/a"] = [
            refusal("FORGE_UNAVAILABLE", 503),
            refusal("FORGE_RATE_LIMITED", 429),
            refusal("FORGE_UNAVAILABLE", 503),
            forge_budget.held(self.clock.now + 5),
        ]
        for _ in range(4):
            self.listing.run_pass()
        a = self.answers()[A]
        self.assertEqual(("unknown", 2), (a["state"], a["failures"]))

    def test_a_listed_repository_that_fails_keeps_its_listing_while_the_count_accepts_its_age(self):
        self.listing.run_pass()
        self.refuse("a", "FORGE_UNAVAILABLE", 503, times=5)
        for _ in range(4):
            self.listing.run_pass()
        # The fifth failure finds the listing exactly as old as the count accepts: still kept.
        self.clock.now += proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS
        self.listing.run_pass()
        self.assertEqual("listed", self.answers(max_age=proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS)[A]["state"])
        self.assertEqual([], self.listing.read()["countedNone"])

    def test_a_listing_kept_through_failed_refreshes_says_how_many_and_stops_when_one_succeeds(self):
        self.listing.run_pass()
        self.assertNotIn("failures", self.answers()[A])
        self.fail_for("a", 2)
        self.assertEqual(("listed", 2), (self.answers()[A]["state"], self.answers()[A]["failures"]))
        self.clock.now += 600
        self.listing.run_pass()
        self.assertNotIn("failures", self.answers()[A])

    def fail_for(self, name, passes):
        """`passes` passes ten minutes apart in which the forge fails `name` with a 502."""
        for _ in range(passes):
            self.refuse(name, "FORGE_UNAVAILABLE", 502)
            self.clock.now += 600
            self.listing.run_pass()

    def test_a_listed_repository_failing_for_longer_than_the_count_accepts_counts_as_none(self):
        self.forge.proposals["acme/a"] = [proposal(7)]
        self.listing.run_pass()
        day = proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS
        # 24 hours of failed passes: the listing is as old as the count accepts, and kept.
        self.fail_for("a", 6 * 24)
        self.assertEqual("listed", self.answers(max_age=day)[A]["state"])
        self.assertEqual([], self.listing.read()["countedNone"])
        # The next failed pass finds it older: the listing ends and the repository answers `none`.
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.fail_for("a", 1)
        self.assertEqual(3, len(logs.output), logs.output)
        self.assertIn(f"{A} kept listing was read 87000 seconds ago, longer than the 86400", logs.output[0])
        self.assertIn(
            "its last 145 refreshes failed: the listing ends and its rows stay as the last known ones", logs.output[0]
        )
        self.assertIn(f"{A} is now counted at its last known open proposals (1) reason=failed_refreshes", logs.output[1])
        self.assertIn(f"{A} was not refreshed", logs.output[2])
        answer = self.listing.read(max_age=day)
        a = answer["repositories"][0]
        self.assertEqual(
            ("none", "failed_refreshes", "2027-01-16T08:10:00Z", [7]),
            (a["state"], a["reason"], a["since"], [row["number"] for row in a["proposals"]]),
        )
        self.assertEqual({"repository", "path", "state", "reason", "since", "proposals"}, set(a))
        self.assertEqual(
            [{"repository": A, "reason": "failed_refreshes", "since": "2027-01-16T08:10:00Z"}], answer["countedNone"]
        )
        self.assertEqual({"not_found": 0, "failed_refreshes": 1}, self.listing.counted_none())
        # A reader that accepts any age gets the same `none`.
        self.assertEqual(a, self.answers()[A])
        # 25 hours in all: it stays on the list from its first time.
        self.fail_for("a", 5)
        self.assertEqual("2027-01-16T08:10:00Z", self.answers(max_age=day)[A]["since"])

    def test_an_old_listing_needs_three_failed_refreshes_in_a_row_to_count_as_none(self):
        self.listing.run_pass()
        day = proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS
        # The pass is held for more than a day, then the forge fails twice.
        self.clock.now += day + 600
        self.fail_for("a", 2)
        self.assertEqual(("unknown", "too_old"), (self.answers(max_age=day)[A]["state"], self.answers(max_age=day)[A]["reason"]))
        self.fail_for("a", 1)
        self.assertEqual(("none", "failed_refreshes"), (self.answers(max_age=day)[A]["state"], self.answers(max_age=day)[A]["reason"]))

    def test_a_read_between_two_failed_refreshes_ends_a_listing_that_passed_the_age_the_count_accepts(self):
        self.forge.proposals["acme/a"] = [proposal(7)]
        self.listing.run_pass()
        day = proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS
        # 24 hours of failed passes: the last failed refresh finds the listing as old as the count accepts, and keeps it.
        self.fail_for("a", 6 * 24)
        self.assertEqual("listed", self.answers(max_age=day)[A]["state"])
        # Five minutes on, before the next pass, the listing is older than that: the read ends it.
        self.clock.now += 300
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            answer = self.listing.read(max_age=day)
        self.assertEqual(2, len(logs.output), logs.output)
        self.assertIn(f"{A} kept listing was read 86700 seconds ago, longer than the 86400", logs.output[0])
        self.assertIn("its last 144 refreshes failed: the listing ends", logs.output[0])
        self.assertIn(f"{A} is now counted at its last known open proposals (1) reason=failed_refreshes", logs.output[1])
        a = answer["repositories"][0]
        self.assertEqual(
            ("none", "failed_refreshes", "2027-01-16T08:05:00Z", [7]),
            (a["state"], a["reason"], a["since"], [row["number"] for row in a["proposals"]]),
        )
        self.assertEqual({"repository", "path", "state", "reason", "since", "proposals"}, set(a))
        self.assertEqual([{"repository": A, "reason": "failed_refreshes", "since": "2027-01-16T08:05:00Z"}], answer["countedNone"])
        self.assertEqual({"not_found": 0, "failed_refreshes": 1}, self.listing.counted_none())
        self.assertEqual(0, self.listing.unknown_answers()["too_old"])
        # A second read, and one that accepts any age, say the same and log nothing more.
        with self.assertNoLogs(proposal_listing.LOGGER, "WARNING"):
            self.assertEqual(a, self.answers(max_age=day)[A])
            self.assertEqual(a, self.answers()[A])
        # The next failed refresh finds no listing to end: the same answer, on the list from the read's time.
        self.clock.now += 300
        self.refuse("a", "FORGE_UNAVAILABLE", 502)
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn(f"{A} was not refreshed", logs.output[0])
        self.assertEqual(a, self.answers(max_age=day)[A])

    def test_a_read_that_accepts_any_age_and_names_another_repository_ends_the_old_failing_listing_too(self):
        self.listing.run_pass()
        self.fail_for("a", 6 * 24)
        self.clock.now += 300
        answer = self.listing.read(scope=(HOST, "acme/b"))
        self.assertEqual([B], [item["repository"] for item in answer["repositories"]])
        self.assertEqual([A], [item["repository"] for item in answer["countedNone"]])
        self.assertEqual("none", self.answers(max_age=proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS)[A]["state"])

    def refused_and_failing_for_a_day(self):
        """`a` refused at every pass, so on the none-list; `b` listed once, then failing for 24 hours of passes."""
        self.forge.proposals["acme/b"] = [proposal(7)]
        self.refuse("a")
        self.listing.run_pass()
        for _ in range(6 * 24):
            self.refuse("a")
            self.refuse("b", "FORGE_UNAVAILABLE", 502)
            self.clock.now += 600
            self.listing.run_pass()

    def test_a_read_that_ends_a_listing_after_the_managed_list_shrank_logs_against_the_list_it_answers_from(self):
        # Eight managed repositories, so up to three may answer `none`; one does.
        self.managed = [f"fake:{HOST}/acme/{name}" for name in "abcdefgh"]
        self.refused_and_failing_for_a_day()
        # The list shrinks to four, so one may; no pass has run since. The read ends the second listing.
        self.managed = self.managed[:4]
        self.clock.now += 300
        day = proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            answer = self.listing.read(max_age=day)
        self.assertEqual(3, len(logs.output), logs.output)
        self.assertIn(f"{B} kept listing was read 86700 seconds ago", logs.output[0])
        self.assertIn(f"{B} has no listing and answers unknown reason=failed_refreshes", logs.output[1])
        self.assertIn("2 repositories have no listing, more than the 1 that may be counted", logs.output[2])
        self.assertEqual((1, True, [A, B]), self.bound_of(answer))
        states = {item["repository"]: (item["state"], item.get("reason")) for item in answer["repositories"]}
        self.assertEqual((("unknown", "not_found"), ("unknown", "read_failed")), (states[A], states[B]))
        # The next pass reads the same list: nothing more about the bound.
        self.refuse("a")
        self.refuse("b", "FORGE_UNAVAILABLE", 502)
        self.clock.now += 300
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual([], [line for line in logs.output if "that may be counted" in line], logs.output)
        self.assertEqual((1, True, [A, B]), self.bound_of(self.listing.read(max_age=day)))

    def test_a_read_that_ends_a_listing_does_not_count_a_repository_that_left_the_managed_list(self):
        # Four managed repositories, so one may answer `none`; one does.
        self.managed = [f"fake:{HOST}/acme/{name}" for name in "abcd"]
        self.refused_and_failing_for_a_day()
        # That one leaves the list, and one may still; no pass has run since. The read ends the second listing.
        self.managed = self.managed[1:]
        self.clock.now += 300
        day = proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            answer = self.listing.read(max_age=day)
        self.assertEqual(2, len(logs.output), logs.output)
        self.assertIn(f"{B} kept listing was read 86700 seconds ago", logs.output[0])
        self.assertIn(f"{B} is now counted at its last known open proposals (1) reason=failed_refreshes", logs.output[1])
        self.assertEqual((1, False, [B]), self.bound_of(answer))
        b = answer["repositories"][0]
        self.assertEqual((B, "none", "failed_refreshes", [7]), (b["repository"], b["state"], b["reason"], [row["number"] for row in b["proposals"]]))
        # The next pass drops the repository that left: it was counted, and the bound was never passed.
        self.refuse("b", "FORGE_UNAVAILABLE", 502)
        self.clock.now += 300
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(2, len(logs.output), logs.output)
        self.assertIn(f"{A} is no longer counted at its last known open proposals: it left the managed list", logs.output[0])
        self.assertIn(f"{B} was not refreshed", logs.output[1])
        self.assertEqual(b, self.listing.read(max_age=day)["repositories"][0])

    @staticmethod
    def bound_of(answer):
        return (answer["noneBound"], answer["noneBoundExceeded"], [item["repository"] for item in answer["countedNone"]])

    def test_a_listing_that_is_old_with_fewer_than_three_failed_refreshes_stays_unknown(self):
        self.listing.run_pass()
        day = proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS
        # Two failures while the listing is young, then no refresh runs at all for 25 hours.
        self.fail_for("a", 2)
        self.clock.now += day + 3600
        answer = self.listing.read(max_age=day)
        self.assertEqual({"too_old"}, {item["reason"] for item in answer["repositories"]})
        self.assertEqual({"unknown"}, {item["state"] for item in answer["repositories"]})
        self.assertEqual([], answer["countedNone"])
        # A rate-limit refusal is no failed refresh either: the pass stops and the listing is kept.
        self.refuse("a", "FORGE_RATE_LIMITED", 429)
        self.listing.run_pass()
        self.assertEqual(("unknown", "too_old"), (self.answers(max_age=day)[A]["state"], self.answers(max_age=day)[A]["reason"]))
        self.assertEqual("listed", self.answers()[A]["state"])

    def test_a_dropped_listing_comes_back_with_the_next_refresh_that_succeeds(self):
        self.listing.run_pass()
        self.fail_for("a", 6 * 25)
        self.assertEqual("none", self.answers()[A]["state"])
        self.forge.proposals["acme/a"] = [proposal(7)]
        self.clock.now += 600
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn(f"{A} is no longer counted at its last known open proposals: it was listed", logs.output[0])
        a = self.answers(max_age=proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS)[A]
        self.assertEqual(("listed", 0, [7]), (a["state"], a["age"], [row["number"] for row in a["proposals"]]))
        self.assertEqual([], self.listing.read()["countedNone"])
        # The failures in a row start again: one more failure keeps the new listing.
        self.fail_for("a", 1)
        self.assertEqual("listed", self.answers()[A]["state"])

    def test_dropped_listings_past_the_bound_answer_unknown(self):
        self.listing.run_pass()
        for _ in range(6 * 24 + 1):
            for name in "abcd":
                self.refuse(name, "FORGE_UNAVAILABLE", 502)
            self.clock.now += 600
            self.listing.run_pass()
        answer = self.listing.read(max_age=proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS)
        self.assertEqual((4, 3, True), (len(answer["countedNone"]), answer["noneBound"], answer["noneBoundExceeded"]))
        states = {item["repository"]: (item["state"], item.get("reason")) for item in answer["repositories"]}
        self.assertEqual(("unknown", "read_failed"), states[A])
        self.assertEqual(("listed", None), states[self.managed[4]])

    def test_leaving_the_list_is_one_warning_and_the_repository_is_listed_again(self):
        self.refuse("a")
        self.listing.run_pass()
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(1, len(logs.output))
        self.assertIn(f"{A} is no longer counted at its last known open proposals: it was listed", logs.output[0])
        self.assertEqual("listed", self.answers()[A]["state"])
        self.assertEqual([], self.listing.read()["countedNone"])

    def test_a_refused_repository_that_then_fails_once_stays_on_the_list_from_its_first_time(self):
        self.refuse("a")
        self.refuse("a", "FORGE_UNAVAILABLE", 503)
        self.refuse("a")
        self.listing.run_pass()
        self.clock.now += 600
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        # The failed refresh is logged; leaving the list is not, because it did not.
        self.assertEqual(1, len(logs.output))
        self.assertIn("was not refreshed", logs.output[0])
        first = self.answers()[A]
        self.clock.now += 600
        with self.assertNoLogs(proposal_listing.LOGGER, "WARNING"):
            self.listing.run_pass()
        for a in (first, self.answers()[A]):
            self.assertEqual(("none", "not_found", "2027-01-15T08:00:00Z"), (a["state"], a["reason"], a["since"]))

    def test_leaving_the_list_says_it_was_listed_only_when_it_was(self):
        self.refuse("a")
        self.listing.run_pass()
        entry = self.listing._entries[A]
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing._too_many(A, entry, 1000)
        left = [line for line in logs.output if "is no longer counted at its last known open proposals" in line]
        self.assertEqual(1, len(left))
        self.assertIn("it has more open pull requests than the listing can read", left[0])
        self.assertNotIn("it was listed", left[0])
        self.assertEqual([], self.listing.read()["countedNone"])

    def test_staying_on_the_list_logs_nothing_and_keeps_the_first_time(self):
        self.refuse("a", times=2)
        self.listing.run_pass()
        self.clock.now += 600
        with self.assertNoLogs(proposal_listing.LOGGER, "WARNING"):
            self.listing.run_pass()
        self.assertEqual("2027-01-15T08:00:00Z", self.answers()[A]["since"])

    def test_a_repository_removed_from_the_managed_list_leaves_with_a_warning(self):
        self.refuse("a")
        self.listing.run_pass()
        self.managed = self.managed[1:]
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertIn("it left the managed list", logs.output[0])
        self.assertEqual({"not_found": 0, "failed_refreshes": 0}, self.listing.counted_none())

    def test_the_log_says_once_when_the_bound_is_passed_and_once_when_it_is_met_again(self):
        for name in "abc":
            self.refuse(name)
        self.refuse("d", times=2)
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        entered = [line for line in logs.output if "is now counted at its last known open proposals" in line]
        self.assertEqual(3, len(entered))
        # The fourth is past the bound of three: it is not logged as counting as none.
        self.assertEqual(1, len([line for line in logs.output if f"{self.managed[3]} has no listing and answers unknown" in line]))
        passed = [line for line in logs.output if "more than the 3 that may be counted" in line]
        self.assertEqual(1, len(passed))
        self.assertIn("4 repositories have no listing", passed[0])
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual(1, len([line for line in logs.output if "within the 3 that may be counted" in line]))
        self.assertEqual(0, len([line for line in logs.output if "more than the 3" in line]))
        # Staying within the bound says nothing more about it.
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertEqual([], [line for line in logs.output if "that may be counted" in line])

    def test_past_the_bound_every_such_repository_is_unknown_and_the_list_is_still_answered(self):
        for name in "abcd":
            self.refuse(name)
        self.listing.run_pass()
        answer = self.listing.read()
        self.assertEqual((3, True, 4), (answer["noneBound"], answer["noneBoundExceeded"], len(answer["countedNone"])))
        states = {item["repository"][-1]: (item["state"], item.get("reason")) for item in answer["repositories"]}
        for name in "abcd":
            self.assertEqual(("unknown", "not_found"), states[name])
        self.assertEqual(("listed", None), states["e"])
        self.assertEqual({"not_found": 4, "failed_refreshes": 0}, self.listing.counted_none())
        # One comes back: the other three are within the bound again.
        self.listing.run_pass()
        self.refuse("b"), self.refuse("c"), self.refuse("d")
        self.listing.run_pass()
        answer = self.listing.read()
        self.assertFalse(answer["noneBoundExceeded"])
        self.assertEqual("none", answer["repositories"][1]["state"])

    def test_leaving_the_list_past_the_bound_does_not_say_it_counted_as_none(self):
        for name in "abcd":
            self.refuse(name)
        self.listing.run_pass()
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        # Past the bound the first to leave answered unknown, and the line says that.
        left = [line for line in logs.output if "it was listed" in line]
        self.assertEqual(4, len(left))
        self.assertIn(f"{A} no longer answers unknown for having no listing: it was listed", left[0])
        self.assertNotIn("is no longer counted at its last known open proposals", left[0])
        # With it gone the other three are within the bound, and answered `none` when they leave.
        for line in left[1:]:
            self.assertIn("is no longer counted at its last known open proposals: it was listed", line)

    def test_a_repository_leaving_the_managed_list_past_the_bound_does_not_say_it_counted_as_none(self):
        for name in "abcd":
            self.refuse(name, times=2)
        self.listing.run_pass()
        self.managed = self.managed[1:]
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        left = [line for line in logs.output if "it left the managed list" in line]
        self.assertEqual(1, len(left))
        self.assertIn(f"{A} no longer answers unknown for having no listing", left[0])

    def test_one_or_two_managed_repositories_never_count_one_as_none(self):
        self.managed = self.managed[:2]
        self.refuse("a")
        self.listing.run_pass()
        answer = self.listing.read()
        self.assertEqual((0, True), (answer["noneBound"], answer["noneBoundExceeded"]))
        self.assertEqual("unknown", answer["repositories"][0]["state"])

    def last_known(self, **kwargs):
        """The numbers `a` is counted at, with its state."""
        a = self.answers(**kwargs)[A]
        return a["state"], [row["number"] for row in a.get("proposals", [])]

    def test_a_listed_repository_the_forge_then_refuses_is_counted_at_the_rows_it_had(self):
        self.forge.proposals["acme/a"] = [proposal(7, source="incident/x"), proposal(8)]
        self.listing.run_pass()
        self.refuse("a")
        with self.assertLogs(proposal_listing.LOGGER, "WARNING") as logs:
            self.listing.run_pass()
        self.assertIn(f"{A} is now counted at its last known open proposals (2) reason=not_found", logs.output[0])
        a = self.answers()[A]
        self.assertEqual(("none", "not_found"), (a["state"], a["reason"]))
        self.assertEqual([(7, "incident/x"), (8, "agent/fix")], [(row["number"], row["source"]) for row in a["proposals"]])
        # The rows stay for as long as the forge refuses it.
        self.refuse("a", times=2)
        for _ in range(2):
            self.clock.now += 600
            self.listing.run_pass()
        self.assertEqual(("none", [7, 8]), self.last_known())

    def test_a_dropped_listing_keeps_its_rows_and_the_proposal_the_broker_opened_into_it(self):
        self.forge.proposals["acme/a"] = [proposal(7)]
        self.listing.run_pass()
        self.fail_for("a", 6)
        # Opened while the forge fails: it joins the kept listing, which no refresh replaces.
        self.listing.opened(self.forge, "acme/a", proposal(9, source="incident/y"))
        self.fail_for("a", 6 * 24)
        self.assertEqual(("none", [7, 9]), self.last_known(max_age=proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS))

    def test_a_proposal_the_broker_opens_in_a_repository_with_no_listing_joins_its_last_known_rows(self):
        self.forge.proposals["acme/a"] = [proposal(7)]
        self.listing.run_pass()
        self.refuse("a")
        self.listing.run_pass()
        self.listing.opened(self.forge, "acme/a", proposal(9, source="incident/y"))
        # Told twice, it is kept once.
        self.listing.opened(self.forge, "acme/a", proposal(9, source="incident/y"))
        a = self.answers()[A]
        self.assertEqual(("none", [7, 9]), (a["state"], [row["number"] for row in a["proposals"]]))
        self.assertEqual("incident/y", a["proposals"][1]["source"])
        self.assertNotIn("readAt", a)

    def test_a_proposal_opened_in_a_repository_never_listed_is_its_only_last_known_row(self):
        self.refuse("a")
        self.refuse("b", "FORGE_UNAVAILABLE", 503, times=3)
        self.listing.run_pass()
        self.listing.opened(self.forge, "acme/a", proposal(9, source="incident/y"))
        self.assertEqual(("none", [9]), self.last_known())
        # One opened before three failed refreshes in a row is kept the same way.
        self.listing.opened(self.forge, "acme/b", proposal(4))
        self.assertEqual("unknown", self.answers()[self.managed[1]]["state"])
        for _ in range(2):
            self.clock.now += 600
            self.listing.run_pass()
        b = self.answers()[self.managed[1]]
        self.assertEqual(("none", "failed_refreshes", [4]), (b["state"], b["reason"], [row["number"] for row in b["proposals"]]))

    def test_a_proposal_opened_before_its_repository_s_first_refresh_is_a_last_known_row(self):
        """No refresh has reached the repository: the pass after a start has not run, or it just joined the managed list."""
        self.listing.opened(self.forge, "acme/a", proposal(9, source="incident/y"))
        self.assertEqual("unknown", self.answers()[A]["state"])
        self.refuse("a", "FORGE_UNAVAILABLE", 503, times=3)
        for _ in range(3):
            self.clock.now += 600
            self.listing.run_pass()
        a = self.answers()[A]
        self.assertEqual(("none", "failed_refreshes", [9]), (a["state"], a["reason"], [row["number"] for row in a["proposals"]]))
        # One that joins the managed list between two passes, and one the forge then refuses.
        joined = f"fake:{HOST}/acme/h"
        self.managed.append(joined)
        self.listing.opened(self.forge, "acme/h", proposal(5))
        self.refuse("h")
        self.clock.now += 600
        self.listing.run_pass()
        c = self.answers()[joined]
        self.assertEqual(("none", "not_found", [5]), (c["state"], c["reason"], [row["number"] for row in c["proposals"]]))
        # A repository that is not managed gets no entry.
        self.listing.opened(self.forge, "acme/zz", proposal(6))
        self.assertNotIn("zz", "".join(self.answers()))

    def test_a_first_refresh_that_runs_while_a_proposal_is_being_added_does_not_lose_it(self):
        """The pass reaches the repository between `opened()`'s two looks at the entries, and its listing fails."""
        joined = f"fake:{HOST}/acme/h"
        self.managed.append(joined)
        self.refuse("h", "FORGE_UNAVAILABLE", 503, times=3)
        real = self.listing._managed

        def managed():
            self.listing._managed = real
            self.listing.run_pass()
            return real()

        self.listing._managed = managed
        self.listing.opened(self.forge, "acme/h", proposal(5))
        for _ in range(2):
            self.clock.now += 600
            self.listing.run_pass()
        c = self.answers()[joined]
        self.assertEqual(("none", "failed_refreshes", [5]), (c["state"], c["reason"], [row["number"] for row in c["proposals"]]))

    def test_a_proposal_opened_before_the_first_refresh_is_listed_once_when_the_refresh_succeeds(self):
        self.listing.opened(self.forge, "acme/a", proposal(9))
        self.forge.proposals["acme/a"] = [proposal(9), proposal(2)]
        self.listing.run_pass()
        a = self.answers()[A]
        self.assertEqual(("listed", [9, 2]), (a["state"], [row["number"] for row in a["proposals"]]))

    def test_a_repository_never_listed_is_counted_at_no_rows(self):
        self.refuse("a", "FORGE_UNAVAILABLE", 503, times=3)
        for _ in range(3):
            self.clock.now += 600
            self.listing.run_pass()
        a = self.answers()[A]
        self.assertEqual(("none", "failed_refreshes", []), (a["state"], a["reason"], a["proposals"]))

    def test_a_refresh_that_succeeds_replaces_the_last_known_rows(self):
        self.forge.proposals["acme/a"] = [proposal(7), proposal(8)]
        self.listing.run_pass()
        self.refuse("a")
        self.listing.run_pass()
        self.listing.opened(self.forge, "acme/a", proposal(9))
        self.assertEqual(("none", [7, 8, 9]), self.last_known())
        # 7 and 9 were merged while the forge refused the repository.
        self.forge.proposals["acme/a"] = [proposal(8)]
        self.listing.run_pass()
        self.assertEqual(("listed", [8]), self.last_known())
        # Refused again, it is counted at the new listing, not at the rows before it.
        self.refuse("a")
        self.listing.run_pass()
        self.assertEqual(("none", [8]), self.last_known())

    def test_a_repository_that_leaves_the_managed_list_loses_its_last_known_rows(self):
        self.forge.proposals["acme/a"] = [proposal(7)]
        self.listing.run_pass()
        self.refuse("a")
        self.listing.run_pass()
        self.assertEqual(("none", [7]), self.last_known())
        self.managed = self.managed[1:]
        self.listing.run_pass()
        self.assertNotIn(A, self.answers())
        # Back on the list and refused before any listing: nothing is remembered.
        self.managed = [A, *self.managed]
        self.refuse("a")
        self.listing.run_pass()
        self.assertEqual(("none", []), self.last_known())

    def test_past_the_bound_the_last_known_rows_are_not_answered(self):
        for name in "abcd":
            self.forge.proposals[f"acme/{name}"] = [proposal(7)]
        self.listing.run_pass()
        for name in "abcd":
            self.refuse(name)
        self.listing.run_pass()
        answer = self.listing.read()
        self.assertTrue(answer["noneBoundExceeded"])
        for item in answer["repositories"][:4]:
            self.assertEqual(("unknown", "not_found"), (item["state"], item["reason"]))
            self.assertNotIn("proposals", item)
        # One is listed again: the other three are within the bound, each counted at its rows.
        for name in "bcd":
            self.refuse(name)
        self.listing.run_pass()
        answer = self.listing.read()
        self.assertFalse(answer["noneBoundExceeded"])
        for item in answer["repositories"][1:4]:
            self.assertEqual(("none", [7]), (item["state"], [row["number"] for row in item["proposals"]]))


class OperatorReadings(ListingCase):
    def test_each_repository_answered_unknown_is_counted_by_reason(self):
        zero = dict.fromkeys(proposal_listing.UNKNOWN_REASONS, 0)
        self.assertEqual(zero, self.listing.unknown_answers())
        # Nothing listed yet: one for each managed repository in the answer.
        self.listing.read()
        self.assertEqual({**zero, "never_listed": len(self.managed)}, self.listing.unknown_answers())
        self.forge.errors["acme/b"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.listing.run_pass()
        # A request for one repository adds one; a listed or none answer adds none.
        self.listing.read(scope=self.listing.scope(self.forge, "acme/b"))
        self.listing.read(scope=self.listing.scope(self.forge, "acme/a"))
        self.assertEqual(
            {**zero, "never_listed": len(self.managed), "read_failed": 1}, self.listing.unknown_answers()
        )
        self.clock.now += 700
        self.listing.read(max_age=60)
        counted = self.listing.unknown_answers()
        self.assertEqual((len(self.managed) - 1, 2), (counted["too_old"], counted["read_failed"]))
        # The answer is a copy.
        counted["too_old"] = 0
        self.assertEqual(len(self.managed) - 1, self.listing.unknown_answers()["too_old"])

    def test_the_oldest_age_is_absent_until_a_repository_is_listed(self):
        self.assertIsNone(self.listing.oldest_age())
        self.forge.errors["acme/b"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.listing.run_pass()
        self.clock.now += 700
        self.forge.errors["acme/a"] = [refusal("FORGE_UNAVAILABLE", 503)]
        self.listing.run_pass()
        self.clock.now += 10
        self.assertEqual(self.listing.oldest_age(), 710)

    def test_a_pass_inside_its_interval_has_no_lag(self):
        self.listing.run_pass()
        self.assertEqual(self.listing.lag(), 0)

    def test_passes_that_cannot_start_on_an_unreadable_managed_list_count_as_lag(self):
        self.listing.run_pass()
        readable = self.listing._managed

        def unreadable():
            raise OSError("not mounted")

        self.listing._managed = unreadable
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual(self.listing.lag(), 0)
        self.clock.now += 600
        self.listing.run_pass()
        self.clock.now += 100
        self.assertEqual(self.listing.lag(), 700)
        self.listing._managed = readable
        self.listing.run_pass()
        self.assertEqual(self.listing.lag(), 0)

    def test_a_pass_that_ends_behind_its_timer_reports_how_far_and_logs_one_line(self):
        self.forge.errors["acme/a"] = [refusal("FORGE_RATE_LIMITED", 429)]
        self.listing.run_pass()
        self.clock.now += 650
        self.assertEqual(self.listing.lag(), 50)
        with self.assertLogs(proposal_listing.LOGGER, "INFO") as logs:
            self.listing.run_pass()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("50 seconds behind", logs.output[0])
        self.assertEqual(self.listing.lag(), 50)
        self.listing.run_pass()
        self.assertEqual(self.listing.lag(), 0)

    def test_the_wait_is_to_the_retry_time_when_held_and_to_the_next_interval_otherwise(self):
        self.listing.run_pass()
        self.clock.now += 100
        self.assertEqual(self.listing._wait(None), 500)
        self.assertEqual(self.listing._wait(self.clock.now + 30), 30)
        # A hold of the budget's is looked at again within one interval.
        self.assertEqual(self.listing._wait(self.clock.now + 7200), proposal_listing.LISTING_INTERVAL_SECONDS)
        self.assertEqual(self.listing._wait(self.clock.now - 5), proposal_listing.HELD_RETRY_MIN_SECONDS)

    def test_a_wait_the_forge_asked_for_is_kept_whole_up_to_the_budget_s_longest_hold(self):
        for asked, expected in (
            (30, 30),
            (LONG_FORGE_WAIT_SECONDS, LONG_FORGE_WAIT_SECONDS),
            (forge_budget.MAX_HOLD_SECONDS * 2, forge_budget.MAX_HOLD_SECONDS),
        ):
            with self.subTest(asked=asked):
                self.listing._forge_asked_until = self.clock.now + asked
                self.assertEqual(self.listing._wait(self.clock.now + asked), expected)
                # Another retry time is not the forge's: the interval bounds it.
                self.assertEqual(
                    self.listing._wait(self.clock.now + asked + 7200), proposal_listing.LISTING_INTERVAL_SECONDS
                )


class TimerThread(ListingCase):
    """The real timer thread: `start`, `_loop` and `stop`. Every wait in the
    test is on an event the thread sets, with a bound that only a hang reaches."""

    def setUp(self):
        super().setUp()
        self.managed = [A]
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.thread = None

    def tearDown(self):
        self.listing.stop()
        if self.thread is not None:
            self.thread.join(THREAD_WAIT_SECONDS)

    def test_start_runs_a_pass_and_stop_ends_the_thread_while_it_waits_for_the_next(self):
        # After a pass the thread asks how long to wait: the whole interval
        # (ten minutes on this clock), which only `stop` can end.
        waits = []
        waiting = threading.Event()
        real_wait = self.listing._wait

        def wait(retry_at):
            waits.append(real_wait(retry_at))
            waiting.set()
            return waits[-1]

        self.listing._wait = wait
        self.thread = self.listing.start()
        self.assertEqual((self.thread.name, self.thread.daemon), (proposal_listing.THREAD_NAME, True))
        self.assertTrue(waiting.wait(THREAD_WAIT_SECONDS), "no pass finished after start")
        self.assertEqual([(repo, page) for repo, page, _ in self.forge.listed], [("acme/a", 1)])
        self.assertEqual(waits, [proposal_listing.LISTING_INTERVAL_SECONDS])
        self.listing.stop()
        self.thread.join(THREAD_WAIT_SECONDS)
        self.assertFalse(self.thread.is_alive(), "stop did not end the timer thread")
        self.assertEqual(self.answers()[A]["state"], "listed")

    def test_a_pass_that_raises_does_not_end_the_loop_and_the_position_is_dropped(self):
        seen = []
        second = threading.Event()

        def run_pass():
            seen.append(self.listing._pending)
            if len(seen) == 1:
                # A position left by the pass that fails.
                self.listing._pending = deque([A])
                raise RuntimeError("boom")
            second.set()
            return None

        self.listing.run_pass = run_pass
        self.listing._wait = lambda retry_at: 0.0
        with self.assertLogs(proposal_listing.LOGGER, level="ERROR") as logs:
            self.thread = self.listing.start()
            self.assertTrue(second.wait(THREAD_WAIT_SECONDS), "the loop did not run a pass after the one that raised")
        self.assertIn("proposal listing: the refresh pass failed", logs.output[0])
        self.assertEqual(seen[:2], [None, None])
        self.listing.stop()
        self.thread.join(THREAD_WAIT_SECONDS)
        self.assertFalse(self.thread.is_alive())

    def test_stop_before_start_runs_no_pass(self):
        self.listing.stop()
        self.thread = self.listing.start()
        self.thread.join(THREAD_WAIT_SECONDS)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.forge.listed, [])


# How many repositories one combined request of the test forge names.
COMBINED_SIZE = 2
D = f"fake:{HOST}/acme/d"


class CombinedForge(FakeForge):
    """A forge with a combined request for open proposals, answered from the same memory."""

    batch_sizes = {providers.BATCH_PROPOSALS_OPEN: COMBINED_SIZE}

    def __init__(self):
        super().__init__()
        self.asked: list[tuple[tuple[str, ...], str]] = []
        self.batch_errors: list[Exception] = []
        self.missing: set[str] = set()
        self.answer_for: dict[str, object] = {}
        self.on_batch = None
        self.queries: list[dict] = []

    def batch_list(self, graphql, repos, query):
        assert callable(graphql)
        job = self.budget.current_job() if self.budget is not None else ""
        self.asked.append((tuple(repos), job))
        self.queries.append(dict(query))
        if self.on_batch is not None:
            self.on_batch(repos)
        if self.batch_errors:
            raise self.batch_errors.pop(0)
        answers = {}
        for repo in repos:
            if repo in self.answer_for:
                answers[repo] = self.answer_for[repo]
            elif repo in self.missing:
                answers[repo] = {"missing": True}
            else:
                # Filtered on the author by the forge, most rows asked at most.
                own = [dict(item, author=query["author"]) for item in self.proposals.get(repo, []) if item["author"] == "kube-agents"]
                answers[repo] = providers.batch_answer(query["shape"], own, query["rows"])
        return answers


class CombinedTransport(FakeTransport):
    def graphql(self, query, variables=None):
        raise AssertionError("the fake forge answers a combined request itself")


class CombinedCase(ListingCase):
    def setUp(self):
        super().setUp()
        self.forge = CombinedForge()
        self.forge.login = "kube-agents"
        self.managed = [A, B, C]
        self.transport = CombinedTransport
        self.listing = self.make()

    def make(self, budget=None):
        self.budget = budget
        self.forge.budget = budget
        return ProposalListing(
            registry=FakeRegistry(self.forge),
            transport_for=lambda forge, repo: self.transport(forge),
            managed_repositories=lambda: list(self.managed),
            budget=budget,
            clock=self.clock,
            monotonic=self.clock,
        )

    def repos_asked(self):
        return [repos for repos, _ in self.forge.asked]

    def listed(self):
        return [(repo, page) for repo, page, _ in self.forge.listed]


class CombinedRefresh(CombinedCase):
    def test_a_forge_with_a_combined_request_is_asked_several_repositories_a_request_and_none_one_by_one(self):
        self.forge.proposals["acme/a"] = [proposal(1), proposal(2, author="alice")]
        self.forge.proposals["acme/c"] = [proposal(7, updated="2026-12-02T00:00:00Z")]
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual(self.repos_asked(), [("acme/a", "acme/b"), ("acme/c",)])
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.forge.queries[0], {"shape": "proposals-open", "rows": 20, "author": "kube-agents"})
        answers = self.answers()
        self.assertEqual([answers[key]["state"] for key in (A, B, C)], ["listed"] * 3)
        self.assertEqual(
            answers[A]["proposals"],
            [{"number": 1, "source": "agent/fix", "sourceRepo": "acme/a", "labels": ["risk:low"], "updated": "2026-12-01T00:00:00Z"}],
        )
        self.assertEqual(answers[B]["proposals"], [])
        self.assertEqual([row["number"] for row in answers[C]["proposals"]], [7])
        self.assertEqual((answers[A]["login"], answers[A]["readAt"]), ("kube-agents", "2027-01-15T08:00:00Z"))
        self.assertIsNone(self.listing._pending)
        self.assertEqual(self.listing.connection(A), (vcs_readings.CONNECTION_OK, START))

    def test_a_repository_that_answers_as_many_rows_as_were_asked_is_listed_to_its_end_in_the_same_pass(self):
        self.forge.proposals["acme/a"] = [proposal(n) for n in range(1, 26)]
        self.forge.proposals["acme/b"] = [proposal(n) for n in range(1, 20)]
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual(self.repos_asked(), [("acme/a", "acme/b"), ("acme/c",)])
        # Only the repository that may hold more is listed on its own.
        self.assertEqual(self.listed(), [("acme/a", 1)])
        answers = self.answers()
        self.assertEqual(len(answers[A]["proposals"]), 25)
        self.assertEqual(len(answers[B]["proposals"]), 19)

    def test_a_repository_the_combined_request_has_no_answer_for_is_ended_by_its_own_listing(self):
        self.forge.proposals["acme/b"] = [proposal(3)]
        self.forge.missing.add("acme/a")
        self.forge.errors["acme/a"] = [refusal("FORGE_NOT_FOUND", 404)]
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING"):
            self.assertIsNone(self.listing.run_pass())
        self.assertEqual(self.listed(), [("acme/a", 1)])
        answers = self.answers()
        self.assertEqual((answers[A]["state"], answers[A]["reason"]), ("none", "not_found"))
        self.assertEqual([row["number"] for row in answers[B]["proposals"]], [3])
        self.assertEqual(answers[C]["state"], "listed")

    def test_a_refused_combined_request_lists_the_forge_s_repositories_one_by_one_for_that_pass_only(self):
        self.forge.proposals["acme/c"] = [proposal(5)]
        self.forge.batch_errors = [refusal("FORGE_CALL_FAILED", 502)]
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
            self.assertIsNone(self.listing.run_pass())
        # One refused request, not one for each chunk; then every repository on its own.
        self.assertEqual(self.repos_asked(), [("acme/a", "acme/b")])
        self.assertEqual(self.listed(), [("acme/a", 1), ("acme/b", 1), ("acme/c", 1)])
        self.assertEqual([self.answers()[key]["state"] for key in (A, B, C)], ["listed"] * 3)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"the combined request to {HOST} failed type=WorkspaceError code=FORGE_CALL_FAILED", logs.output[0])
        # The next pass asks the combined request again.
        self.clock.now += 600
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual(self.repos_asked()[1:], [("acme/a", "acme/b"), ("acme/c",)])
        self.assertEqual(len(self.forge.listed), 3)

    def test_a_rate_limited_combined_request_stops_the_run_and_nothing_else_is_asked(self):
        self.managed = [A, B, C, D]
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.forge.proposals["acme/c"] = [proposal(9)]
        self.assertIsNone(self.listing.run_pass())
        self.clock.now += 600
        self.forge.asked.clear()
        self.forge.proposals["acme/a"] = [proposal(1), proposal(2)]
        self.forge.proposals["acme/c"] = []

        def refuse_second(repos):
            if len(self.forge.asked) == 2:
                raise refusal("FORGE_RATE_LIMITED", 429)

        self.forge.on_batch = refuse_second
        retry_at = self.listing.run_pass()
        self.assertEqual(retry_at, self.clock.now + proposal_listing.HELD_RETRY_SECONDS)
        # The refused request is not sent again in the run, and no repository is listed on its own.
        self.assertEqual(self.repos_asked(), [("acme/a", "acme/b"), ("acme/c", "acme/d")])
        self.assertEqual(self.listed(), [])
        answers = self.answers()
        self.assertEqual([row["number"] for row in answers[A]["proposals"]], [1, 2])
        # The refused chunk stays as it was: its rows, its read time, no failure.
        self.assertEqual(([row["number"] for row in answers[C]["proposals"]], answers[C]["age"]), ([9], 600))
        self.assertNotIn("failures", answers[C])
        self.assertEqual(list(self.listing._pending), [C, D])
        # When the pass goes on, only the repositories still pending are asked.
        self.clock.now = retry_at
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual(self.repos_asked()[2:], [("acme/c", "acme/d")])
        self.assertEqual(self.answers()[C]["proposals"], [])

    def test_a_combined_request_the_budget_holds_returns_the_budget_s_retry_time(self):
        self.forge.batch_errors = [forge_budget.held(START + 5000)]
        self.assertEqual(self.listing.run_pass(), START + 5000)
        self.assertEqual((len(self.forge.asked), self.listed()), (1, []))
        self.assertEqual(self.answers()[A]["reason"], "never_listed")
        self.assertEqual(list(self.listing._pending), [A, B, C])

    def test_a_read_transport_with_no_combined_request_lists_one_by_one(self):
        self.transport = FakeTransport
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
            self.assertIsNone(self.listing.run_pass())
        self.assertEqual((self.forge.asked, self.listed()), ([], [("acme/a", 1), ("acme/b", 1), ("acme/c", 1)]))
        self.assertIn("type=ForgeUnsupported", logs.output[0])

    def test_an_answer_that_is_not_the_promised_shape_is_never_stored_and_ends_the_combined_requests_of_the_pass(self):
        self.forge.proposals["acme/a"] = [proposal(1)]
        self.forge.proposals["acme/b"] = [proposal(2)]
        self.forge.answer_for["acme/a"] = {"proposals": [{"number": "1"}], "complete": True}
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
            self.assertIsNone(self.listing.run_pass())
        self.assertEqual(self.repos_asked(), [("acme/a", "acme/b")])
        # B was answered whole and is not asked again; A and C are listed on their own.
        self.assertEqual(self.listed(), [("acme/a", 1), ("acme/c", 1)])
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [1])
        self.assertEqual([row["number"] for row in self.answers()[B]["proposals"]], [2])
        self.assertIn("type=_CombinedUnreadable", logs.output[0])

    def test_a_row_another_account_authored_is_not_kept(self):
        self.forge.answer_for["acme/a"] = {
            "proposals": [dict(proposal(1), author="Kube-Agents"), dict(proposal(2), author="alice")],
            "complete": True,
        }
        self.listing.run_pass()
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [1])

    def test_a_proposal_the_broker_opens_while_a_combined_request_is_in_flight_is_kept_with_its_answer(self):
        self.forge.on_batch = lambda repos: "acme/a" in repos and self.listing.opened(self.forge, "acme/a", proposal(4))
        self.assertIsNone(self.listing.run_pass())
        self.assertEqual([row["number"] for row in self.answers()[A]["proposals"]], [4])
        self.assertIsNone(self.listing._entries[A].opened)

    def test_a_listing_walk_a_hold_stopped_goes_on_from_its_page_before_any_combined_request(self):
        self.forge.proposals["acme/a"] = [proposal(n) for n in range(1, 151)]
        self.forge.proposals["acme/b"] = [proposal(1)]
        pages = []

        def hold_page_two(repo):
            pages.append(self.forge.listed[-1][1])
            if pages == [1, 2]:
                raise refusal("FORGE_RATE_LIMITED", 429)

        self.forge.on_list = hold_page_two
        retry_at = self.listing.run_pass()
        self.assertIsNotNone(retry_at)
        self.assertEqual((self.repos_asked(), self.listed()), ([("acme/a", "acme/b")], [("acme/a", 1), ("acme/a", 2)]))
        self.assertEqual(list(self.listing._pending), [A, C])
        self.clock.now = retry_at
        self.assertIsNone(self.listing.run_pass())
        # Page 2 again, never page 1, and no combined request names the repository meanwhile.
        self.assertEqual(self.listed()[2:], [("acme/a", 2)])
        self.assertEqual(self.repos_asked()[1:], [("acme/c",)])
        self.assertEqual(len(self.answers()[A]["proposals"]), 150)
        self.assertEqual(self.answers()[A]["readAt"], "2027-01-15T08:00:00Z")

    def test_a_combined_request_is_counted_under_the_listing_s_job_after_the_first_pass(self):
        self.listing = self.make(ForgeBudget(clock=self.clock))
        self.listing.run_pass()
        self.clock.now += 600
        self.listing.run_pass()
        self.assertEqual({job for _, job in self.forge.asked[2:]}, {forge_budget.JOB_PROPOSAL_LISTING})
        self.assertEqual(len(self.forge.asked), 4)

    def report(self, remaining):
        for key in self.managed:
            self.budget.observe(
                forge_budget.quota_key(self.forge, key.split("/", 1)[1]),
                "fake",
                SimpleNamespace(limit=5000, remaining=remaining, reset_at=self.clock.now + 3600),
            )

    def test_a_combined_request_names_no_job_only_when_every_repository_in_it_is_on_its_first_refresh(self):
        self.listing = self.make(ForgeBudget(self.clock, calls_per_window=5000, monotonic=self.clock))
        self.managed = [A, B]
        self.report(remaining=4000)
        self.listing.run_pass()
        self.assertEqual(self.forge.asked, [(("acme/a", "acme/b"), forge_budget.JOB_NONE)])
        # A repository that joins is on its first refresh; the one asked with it is not.
        self.managed = [A, C, D]
        self.clock.now += 600
        self.report(remaining=4000)
        self.listing.run_pass()
        self.assertEqual(
            self.forge.asked[1:],
            [(("acme/a", "acme/c"), forge_budget.JOB_PROPOSAL_LISTING), (("acme/d",), forge_budget.JOB_NONE)],
        )

    def test_a_first_combined_request_is_the_listing_s_job_while_the_forge_reports_no_more_than_the_reserve(self):
        self.listing = self.make(ForgeBudget(self.clock, calls_per_window=5000, monotonic=self.clock))
        self.managed = [A, B]
        self.listing.run_pass()
        self.assertEqual([job for _, job in self.forge.asked], [forge_budget.JOB_PROPOSAL_LISTING])

    def test_a_credential_that_cannot_name_itself_sends_no_combined_request(self):
        self.forge.login = ""
        with self.assertLogs(proposal_listing.LOGGER, level="INFO") as logs:
            self.assertIsNone(self.listing.run_pass())
        self.assertEqual((self.forge.asked, self.listed(), self.forge.whoami_calls), ([], [], 1))
        self.assertEqual([self.answers()[key]["reason"] for key in (A, B, C)], ["read_failed"] * 3)
        # The combined request writes no line of its own for it.
        self.assertFalse([line for line in logs.output if "combined request" in line])

    def test_a_credential_that_cannot_name_itself_is_logged_once_a_pass_on_a_forge_with_a_combined_request(self):
        # As on a forge with none: one warning a pass, for the first
        # repository on the credential, and one identity call a pass.
        self.forge.login = ""
        for failures in (1, 2):
            with self.assertLogs(proposal_listing.LOGGER, level="WARNING") as logs:
                self.assertIsNone(self.listing.run_pass())
            self.assertEqual(len(logs.output), 1, logs.output)
            self.assertIn(f"{A} was not refreshed type=IdentityUnknown code=FORGE_IDENTITY_UNKNOWN failures={failures}", logs.output[0])
            self.assertEqual((self.forge.asked, self.listed(), self.forge.whoami_calls), ([], [], failures))
            self.assertEqual([self.answers()[key]["failures"] for key in (A, B, C)], [failures] * 3)
            self.assertIsNone(self.listing._pending)
            self.clock.now += 600

    def test_a_forge_s_repositories_on_two_credentials_are_never_named_in_one_combined_request(self):
        self.forge.quota_scope = lambda repo: repo.split("/")[0]
        other = f"fake:{HOST}/beta/a"
        self.managed = [A, other]
        self.forge.proposals["beta/a"] = [proposal(8)]
        self.assertIsNone(self.listing.run_pass())
        # Two fit one request; they are on two credentials, so each has its own.
        self.assertEqual(self.repos_asked(), [("acme/a",), ("beta/a",)])
        # Each credential is asked who it is.
        self.assertEqual(self.forge.whoami_calls, 2)
        self.assertEqual([row["number"] for row in self.answers()[other]["proposals"]], [8])

    def test_the_same_row_read_to_the_second_and_to_the_millisecond_is_no_change(self):
        # The combined request dates a row to the second; the listing, which
        # the repository takes when the combined request fails, to the millisecond.
        self.forge.proposals["acme/a"] = [proposal(1, updated="2026-12-01T10:20:30Z")]
        self.listing.run_pass()
        before = self.listing.signal(A, 3600)
        self.forge.proposals["acme/a"] = [proposal(1, updated="2026-12-01T10:20:30.456Z")]
        self.forge.batch_errors = [refusal("FORGE_CALL_FAILED", 502)]
        self.clock.now += 600
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING"):
            self.listing.run_pass()
        self.assertEqual(self.listed(), [("acme/a", 1), ("acme/b", 1), ("acme/c", 1)])
        self.assertEqual(self.listing.signal(A, 3600), before)
        self.assertEqual(before.rows, frozenset({(1, "2026-12-01T10:20:30Z")}))
        # A later second is a change.
        self.forge.proposals["acme/a"] = [proposal(1, updated="2026-12-01T10:20:31Z")]
        self.clock.now += 600
        self.listing.run_pass()
        self.assertNotEqual(self.listing.signal(A, 3600), before)



GITLAB_HOST = "gitlab.com"
GITLAB_INFRA, GITLAB_GONE = (f"gitlab:{GITLAB_HOST}/acme/{name}" for name in ("infra", "gone"))


class CombinedOnGitLab(unittest.TestCase):
    """The refresh through the GitLab adapter itself: its combined request, and its listing as the fallback."""

    def setUp(self):
        # Through the `providers` surface, as the broker builds it.
        adapter = next(cls for cls in providers.AVAILABLE if cls.name == "gitlab")
        (self.forge,) = adapter.for_config(
            {"forges": [{"provider": "gitlab", "host": GITLAB_HOST, "token_path": "/var/run/forge/token", "allowed_paths": []}]}
        )
        self.clock = Clock()
        self.sent = []
        self.rest = []
        self.graphql_answers = []
        case = self

        class Transport:
            def whoami(self):
                return "kube-agents"

            def graphql(self, document, variables):
                case.sent.append((document, variables))
                answer = case.graphql_answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer

            def api(self, method, path, **kwargs):
                case.rest.append(path)
                if "gone" in path:
                    raise refusal("FORGE_NOT_FOUND", 404)
                return [
                    {
                        "iid": 3,
                        "state": "opened",
                        "author": {"username": "kube-agents"},
                        "labels": ["risk:low"],
                        "source_branch": "agent/fix",
                        "source_project_id": 1001,
                        "target_project_id": 1001,
                        "updated_at": "2026-10-02T00:00:00.000Z",
                    }
                ]

        registry = SimpleNamespace(resolve=lambda locator: (self.forge, str(locator).partition("/")[2]))
        self.listing = ProposalListing(
            registry=registry,
            transport_for=lambda forge, repo: Transport(),
            managed_repositories=lambda: [GITLAB_INFRA, GITLAB_GONE],
            clock=self.clock,
            monotonic=self.clock,
        )

    def answers(self):
        return {item["repository"]: item for item in self.listing.read()["repositories"]}

    def test_one_combined_request_lists_the_projects_and_a_null_project_is_ended_by_its_own_listing(self):
        node = {
            "iid": "3",
            "updatedAt": "2026-10-02T00:00:00Z",
            "sourceBranch": "agent/fix",
            "sourceProjectId": "gid://gitlab/Project/1001",
            "targetProjectId": "gid://gitlab/Project/1001",
            "labels": {"nodes": [{"title": "risk:low"}]},
        }
        # Sorted, the pass asks acme/gone first (r0), then acme/infra (r1).
        self.graphql_answers = [{"r0": None, "r1": {"mergeRequests": {"nodes": [node]}}}]
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING"):
            self.assertIsNone(self.listing.run_pass())
        self.assertEqual(len(self.sent), 1)
        document, variables = self.sent[0]
        self.assertIn("mergeRequests(state: opened, authorUsername: $author", document)
        self.assertEqual(
            variables, {"author": "kube-agents", "rows": 20, "r0": "acme/gone", "r1": "acme/infra"}
        )
        # Only the project GitLab answered null for cost a call of its own.
        self.assertEqual(len(self.rest), 1)
        self.assertIn("gone", self.rest[0])
        answers = self.answers()
        # With two repositories none may be counted at its last known rows, so it answers unknown.
        self.assertEqual((answers[GITLAB_GONE]["state"], answers[GITLAB_GONE]["reason"]), ("unknown", "not_found"))
        combined = answers[GITLAB_INFRA]["proposals"]
        self.assertEqual(
            combined,
            [{"number": 3, "source": "agent/fix", "sourceRepo": "acme/infra", "labels": ["risk:low"], "updated": "2026-10-02T00:00:00Z"}],
        )
        before = self.listing.signal(GITLAB_INFRA, 3600)
        # The next pass's combined request is refused, so the listing reads the
        # same merge request: the same row, dated to the millisecond, and no change.
        self.graphql_answers = [refusal("FORGE_CALL_FAILED", 502)]
        self.clock.now += 600
        with self.assertLogs(proposal_listing.LOGGER, level="WARNING"):
            self.assertIsNone(self.listing.run_pass())
        listed = self.answers()[GITLAB_INFRA]["proposals"]
        self.assertEqual(listed, [dict(combined[0], updated="2026-10-02T00:00:00.000Z")])
        self.assertEqual(self.listing.signal(GITLAB_INFRA, 3600), before)


if __name__ == "__main__":
    unittest.main()
