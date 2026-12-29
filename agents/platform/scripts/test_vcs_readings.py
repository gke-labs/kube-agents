#!/usr/bin/env python3
"""Tests for the readings sweep (`vcs_readings.py`) against a fake forge."""

from __future__ import annotations

import datetime
import math
import os
import dataclasses
import threading
import time
import unittest
from unittest import mock

import forge_budget
import proposal_listing
import providers
from providers import ForgeUnsupported, IdentityUnknown, WorkspaceError

import vcs_readings
from vcs_readings import (
    ProposalRecord,
    ReadingsSweep,
    Touch,
    bucket_counts,
    classify_touch,
    install_commit_emails,
)

INSTALL = "kube-agents[bot]"
INSTALL_BARE = "kube-agents"
INSTALL_EMAIL = "platform-agent@kube-agents.invalid"
REPO = "fake:github.com/acme/infra"
OTHER_REPO = "fake:github.com/acme/apps"
GITEA_REPO = "gitea:gitea.example.com/acme/infra"
GITHUB_REPO = "github:github.com/acme/infra"
LOGGER_NAME = "credential-proxy.vcs-readings"


def iso(seconds_ago: float) -> str:
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


RECENT = iso(3600)
OLD = "2020-01-01T00:00:00Z"


def rate_limited() -> WorkspaceError:
    return WorkspaceError("slow down", status=429, code="FORGE_RATE_LIMITED")


class FakeTransport:
    """A fresh one per bind, as `sweep_transport_for` builds; it keeps the quota
    the forge's answers reported (`FakeForge.quota`), as `HttpTransport` does."""

    def __init__(self, forge: "FakeForge"):
        self.forge = forge
        self.reading = None

    def quota(self):
        return self.reading

    def whoami(self) -> str:
        self.forge.whoami_calls += 1
        if isinstance(self.forge.login, Exception):
            raise self.forge.login
        return self.forge.login

    def api(self, method, path, **kwargs):
        self.forge.calls.append(path)
        quota = self.forge.quota(path) if callable(self.forge.quota) else self.forge.quota
        if quota is not None:
            self.reading = quota
        if path == "user":
            return {"id": 7, "login": self.forge.login}
        return None


class FakeForge:
    """Answers the sweep's six reads from in-memory proposals and events."""

    COMMIT_CAP = 250

    def __init__(self, host="github.com", login=INSTALL, clamp=None, splits=True, http_user=False):
        self.name = "fake"
        self.hosts = (host,)
        self.whoami_graphql = "" if http_user else f"https://{host}/graphql"
        self.whoami_route = ("user", "login") if http_user else None
        self.login = login
        self.clamp = clamp
        self.splits = splits
        self.proposals: dict[int, dict] = {}
        self.reviews: dict[int, list] = {}
        self.comments: dict[int, list] = {}
        self.commits: dict[int, list] = {}
        self.closers: dict[int, dict] = {}
        self.fail: dict[str, object] = {}
        self.calls: list[str] = []
        self.whoami_calls = 0
        self.list_payloads: list[dict] = []
        self.gate: threading.Event | None = None
        self.entered = threading.Event()
        # Called with the page number before each listing page is served.
        self.before_page = None
        # Proposals whose reviews and comments run past the conversation bound.
        self.long_conversations: set[int] = set()
        # The quota each answer reports: a reading, None for none, or a
        # callable of the route that returns one.
        self.quota = None

    def add(self, number, state="open", author=INSTALL_BARE, created=RECENT, updated=None, source="", **events):
        self.proposals[number] = {
            "number": number,
            "state": state,
            "author": author,
            "authorBot": True,
            "created": created,
            "updated": updated or f"2026-10-{number % 28 + 1:02d}T00:00:00Z#{number}",
            "closed": "",
            "source": source,
        }
        for kind in ("reviews", "comments", "commits"):
            getattr(self, kind)[number] = list(events.get(kind, []))
        if "closer" in events:
            self.closers[number] = events["closer"]

    def _call(self, api, verb, number=None):
        api("GET", verb)
        failure = self.fail.get(verb)
        if callable(failure):
            failure = failure(number)
        if isinstance(failure, Exception):
            raise failure

    def proposal_list_by_author(self, api, repo, payload):
        self.list_payloads.append(dict(payload))
        self.entered.set()
        if self.gate is not None:
            self.gate.wait()
        self._call(api, "list")
        if self.before_page is not None:
            self.before_page(payload["page"])
        items = sorted(self.proposals.values(), key=lambda p: p["updated"], reverse=True)
        served = min(payload["limit"], self.clamp or payload["limit"])
        start = (payload["page"] - 1) * served
        batch = [{k: v for k, v in p.items() if k != "source"} for p in items[start : start + served]]
        return {
            "proposals": batch,
            "count": len(batch),
            "truncated": start + len(batch) < len(items),
            "total": len(items),
        }

    def proposal_tally(self, api, repo, payload):
        self._call(api, "tally")
        states = [p["state"] for p in self.proposals.values()]
        if not self.splits:
            return {"open": states.count("open"), "merged": None, "closed": None}
        return {state: states.count(state) for state in ("open", "merged", "closed")}

    def proposal_reviews(self, api, repo, payload):
        self._call(api, "reviews", payload["number"])
        reviews = self.reviews.get(payload["number"], [])
        truncated = payload["number"] in self.long_conversations
        return {"reviews": reviews, "count": len(reviews), "truncated": truncated}

    def proposal_view(self, api, repo, payload):
        self._call(api, "view", payload["number"])
        assert payload["comments"] is True
        comments = self.comments.get(payload["number"], [])
        return {
            "proposal": dict(self.proposals[payload["number"]]),
            "comments": comments,
            "commentCount": len(comments),
            "commentsTruncated": payload["number"] in self.long_conversations,
        }

    def proposal_commits(self, api, repo, payload):
        self._call(api, "commits", payload["number"])
        rows = self.commits.get(payload["number"], [])[: self.COMMIT_CAP]
        start = (payload["page"] - 1) * payload["limit"]
        batch = rows[start : start + payload["limit"]]
        return {"commits": batch, "count": len(batch), "truncated": len(batch) >= payload["limit"]}

    def proposal_closer(self, api, repo, payload):
        self._call(api, "closer", payload["number"])
        return self.closers.get(payload["number"], {"actor": "", "bot": False})

    def detail_calls(self) -> int:
        return sum(1 for path in self.calls if path in ("reviews", "view", "commits", "closer"))


class FakeRegistry:
    """`providers.Registry.resolve` over `host/path`, keyed by managed key.

    A managed key handed whole, `provider:` and all, is refused the way the
    real registry refuses it: the text before the first `/` reads as a host no
    forge serves.
    """

    def __init__(self, forges: dict[str, FakeForge]):
        self.forges = forges

    def resolve(self, locator):
        host, _, path = locator.partition("/")
        if ":" in host:
            raise ForgeUnsupported(f"{host} is not a forge this install serves")
        for key, forge in self.forges.items():
            if key.partition(":")[2] == locator:
                return forge, path
        raise ForgeUnsupported(f"{host} is not a forge this install serves")


class FakeMetrics:
    def __init__(self):
        self.readings: list[tuple] = []
        self.failures: list[str] = []
        self.forge_health: list[tuple] = []

    def set_readings(self, outcomes, details):
        self.readings.append((outcomes, details))

    def record_reading_failure(self, reason):
        self.failures.append(reason)

    def set_forge_health(self, health):
        self.forge_health.append(tuple(health))


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def review(state, author="alice", bot=False):
    return {"id": 1, "state": state, "author": author, "bot": bot, "created": RECENT}


def comment(kind, author="alice", bot=False, body="looks fine"):
    return {"kind": kind, "author": author, "bot": bot, "body": body}


def commit(author, email, bot=False):
    return {"author": author, "email": email, "bot": bot}


def install_commit():
    # The install's own commit, as a real forge returns it: no linked login,
    # so the translator falls back to the git name, and the install's address.
    return commit("Platform Agent", INSTALL_EMAIL)


class Harness:
    def __init__(
        self,
        forges: dict[str, FakeForge],
        interval=vcs_readings.VCS_READINGS_TTL_SECONDS,
        app_credential=None,
        wall_clock=None,
        budget=None,
        proposal_listing=None,
    ):
        self.forges = forges
        self.metrics = FakeMetrics()
        self.clock = FakeClock()
        self.sweep = ReadingsSweep(
            registry=FakeRegistry(forges),
            transport_for=lambda forge, repo: FakeTransport(forge),
            metrics=self.metrics,
            managed_repositories=lambda: frozenset(forges),
            clock=self.clock,
            interval=interval,
            app_credential=app_credential,
            wall_clock=wall_clock or self.clock,
            budget=budget,
            proposal_listing=proposal_listing,
        )

    def last(self):
        return self.metrics.readings[-1]


# An interval long enough that the per-sweep share of the hourly detail
# budget covers a thousand proposals, for tests that are not about the budget.
WIDE = 3600 * 10


class ReadingsSweepTest(unittest.TestCase):
    def test_a_full_sweep_publishes_every_series_and_bucket(self):
        forge = FakeForge()
        forge.add(1, "open", reviews=[review("commented", author="carol")], commits=[install_commit()])
        forge.add(
            2,
            "merged",
            comments=[comment("issue", author=INSTALL_BARE, bot=True)],
            commits=[install_commit()],
        )
        forge.add(
            3,
            "merged",
            reviews=[review("approved"), review("changes_requested", author="renovate", bot=True)],
            comments=[
                comment("issue", author="dependabot", bot=True),
                comment("review_comment", author="bob"),
                comment("review", author="alice", body="a review's body is not a second touch"),
            ],
            commits=[install_commit()],
        )
        forge.add(
            4,
            "closed",
            commits=[commit("dave", "dave@example.com")],
            closer={"actor": "erin", "bot": False},
        )
        harness = Harness({REPO: forge})

        harness.sweep.run_once()

        outcomes, details = harness.last()
        self.assertEqual((outcomes.open, outcomes.merged, outcomes.closed), (1, 2, 1))
        self.assertEqual(details.closed_by, {"install": 0, "human": 1, "bot": 0})
        self.assertEqual(
            details.touches,
            {
                Touch("review_commented", "human"): 1,
                Touch("review_approved", "human"): 1,
                Touch("review_changes_requested", "bot"): 1,
                Touch("comment", "bot"): 1,
                Touch("review_comment", "human"): 1,
                Touch("commit", "human"): 1,
            },
        )
        inf = float("inf")
        self.assertEqual(
            details.buckets["merged"],
            {0.0: 1, 1.0: 1, 2.0: 2, 3.0: 2, 5.0: 2, 8.0: 2, 13.0: 2, 21.0: 2, inf: 2},
        )
        self.assertEqual(details.buckets["closed"][0.0], 0)
        self.assertEqual(details.buckets["closed"][1.0], 1)
        self.assertEqual(details.buckets["closed"][inf], 1)
        self.assertEqual(details.ignored, 0)
        self.assertEqual(list(details.buckets["merged"])[-1], inf)
        self.assertEqual(harness.metrics.failures, [])
        self.assertGreater(outcomes.taken_at, 0)

    def test_the_installs_unlinked_commit_is_not_a_touch(self):
        emails = install_commit_emails("github.com", INSTALL, None)
        self.assertIsNone(
            classify_touch({"type": "commit", "author": None, "email": INSTALL_EMAIL, "bot": False}, INSTALL, emails)
        )
        self.assertIsNone(
            classify_touch(
                {"type": "commit", "author": "Platform Agent", "email": "platform-agent@users.noreply.github.com", "bot": False},
                INSTALL,
                emails,
            )
        )
        self.assertEqual(
            classify_touch({"type": "commit", "author": None, "email": "dave@example.com", "bot": False}, INSTALL, emails),
            Touch("commit", "human"),
        )
        with mock.patch.dict(os.environ, {"GITHUB_APP_ID": "42", "CREDENTIAL_PROXY_GIT_AUTHOR_EMAIL": "Agent@Corp.example"}):
            emails = install_commit_emails("github.com", INSTALL, os.environ["GITHUB_APP_ID"])
        self.assertIn("42+kube-agents[bot]@users.noreply.github.com", emails)
        self.assertIn("agent@corp.example", emails)
        self.assertIsNone(
            classify_touch({"type": "commit", "author": "x", "email": "agent@corp.example", "bot": False}, INSTALL, emails)
        )

        forge = FakeForge()
        forge.add(1, "merged", commits=[install_commit(), install_commit()])
        harness = Harness({REPO: forge})
        harness.sweep.run_once()
        _, details = harness.last()
        self.assertEqual(details.touches, {})
        self.assertEqual(details.buckets["merged"][0.0], 1)

    def test_a_slash_agent_comment_is_agent_address_not_comment(self):
        emails = install_commit_emails("github.com", INSTALL, None)
        self.assertEqual(
            classify_touch({"type": "comment", "kind": "issue", "author": "alice", "bot": False, "body": "  /agent rebase"}, INSTALL, emails),
            Touch("agent_address", "human"),
        )
        self.assertEqual(
            classify_touch({"type": "comment", "kind": "issue", "author": "alice", "bot": False, "body": "please /agent"}, INSTALL, emails),
            Touch("comment", "human"),
        )
        self.assertEqual(
            classify_touch({"type": "comment", "kind": "review_comment", "author": "alice", "bot": False, "body": "/agent x"}, INSTALL, emails),
            Touch("review_comment", "human"),
        )
        self.assertIsNone(
            classify_touch({"type": "comment", "kind": "issue", "author": INSTALL_BARE, "bot": True, "body": "/agent"}, INSTALL, emails)
        )

        forge = FakeForge()
        forge.add(1, "open", comments=[comment("issue", body="/agent please retry")])
        harness = Harness({REPO: forge})
        harness.sweep.run_once()
        _, details = harness.last()
        self.assertEqual(details.touches, {Touch("agent_address", "human"): 1})

    def test_an_open_proposal_older_than_fourteen_days_with_no_touch_is_ignored(self):
        forge = FakeForge()
        forge.add(1, "open", created=OLD)
        forge.add(2, "open", created=OLD, reviews=[review("approved", author="renovate", bot=True)])
        forge.add(3, "open", created=OLD, comments=[comment("issue")])
        forge.add(4, "open", created=RECENT)
        forge.add(5, "closed", created=OLD)
        harness = Harness({REPO: forge})

        harness.sweep.run_once()

        _, details = harness.last()
        # 1 untouched and 2 touched by a bot only; 3 has a human, 4 is young, 5 is closed.
        self.assertEqual(details.ignored, 2)

    def test_a_foreign_author_in_the_listing_ends_the_repository_with_reason_forge(self):
        forge = FakeForge()
        forge.add(1, "merged")
        forge.add(2, "merged", author="someone-else")
        harness = Harness({REPO: forge})

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        self.assertEqual(harness.metrics.readings, [])
        self.assertEqual(harness.metrics.failures, ["forge"])
        self.assertEqual(forge.detail_calls(), 0)

    def test_a_truncated_github_repository_publishes_exact_state_counts_from_the_tally(self):
        forge = FakeForge()
        for number in range(1, 1102):
            forge.add(number, "merged" if number % 3 else "closed", updated=f"2026-01-01T00:00:00Z{number:05d}")
        forge.add(1102, "open", updated="2026-01-01T00:00:00Z00000")
        harness = Harness({REPO: forge}, interval=WIDE)

        harness.sweep.run_once()

        self.assertEqual(forge.calls.count("list"), vcs_readings.VCS_READINGS_MAX_PAGES)
        self.assertEqual(forge.calls.count("tally"), 1)
        outcomes, details = harness.last()
        states = [p["state"] for p in forge.proposals.values()]
        self.assertEqual(
            (outcomes.open, outcomes.merged, outcomes.closed),
            (states.count("open"), states.count("merged"), states.count("closed")),
        )
        self.assertEqual(outcomes.open, 1)
        # Details cover the thousand most recently updated proposals.
        inf = float("inf")
        self.assertEqual(details.buckets["merged"][inf] + details.buckets["closed"][inf], 1000)
        self.assertEqual(harness.metrics.failures, ["truncated"])

        # The record of a proposal that fell off the end of the walk is kept.
        newest = max(forge.proposals)
        forge.add(newest + 1, "merged", updated="2026-12-31T00:00:00Z")
        harness.sweep.run_once()
        _, details = harness.last()
        self.assertEqual(details.buckets["merged"][inf] + details.buckets["closed"][inf], 1001)

    def test_a_truncated_gitea_repository_withholds_the_outcomes_reading(self):
        forge = FakeForge(host="gitea.example.com", login="kube-agents", clamp=50, splits=False, http_user=True)
        for number in range(1, 1102):
            forge.add(number, "merged", updated=f"2026-01-01T00:00:00Z{number:05d}")
        harness = Harness({"fake:gitea.example.com/acme/infra": forge}, interval=WIDE)

        harness.sweep.run_once()

        # Bounded in proposals under a server that clamps the page size.
        self.assertEqual(forge.calls.count("list"), vcs_readings.VCS_READINGS_MAX_PROPOSALS_GITEA // 50)
        self.assertEqual(forge.list_payloads[0]["authorId"], 7)
        outcomes, _ = harness.last()
        self.assertIsNone(outcomes)
        self.assertEqual(harness.metrics.failures, ["truncated"])

    def test_a_warming_cache_takes_outcomes_and_not_details_until_every_proposal_is_current(self):
        forge = FakeForge()
        for number in range(1, 41):
            forge.add(number, "merged")
        harness = Harness({REPO: forge})

        harness.sweep.run_once()

        outcomes, details = harness.last()
        self.assertEqual(outcomes.merged, 40)
        self.assertIsNone(details)
        self.assertEqual(harness.metrics.failures, ["warming"])

        for _ in range(5):
            harness.clock.now += vcs_readings.VCS_READINGS_TTL_SECONDS
            harness.sweep.run_once()
            if harness.last()[1] is not None:
                break
        outcomes, details = harness.last()
        self.assertIsNotNone(details)
        self.assertEqual(details.buckets["merged"][float("inf")], 40)
        self.assertEqual(harness.metrics.failures[-1], "warming")
        self.assertEqual(harness.metrics.failures.count("warming"), len(harness.metrics.readings) - 1)

    def test_the_cache_is_written_per_proposal_and_a_cut_short_attempt_continues(self):
        forge = FakeForge()
        for number in range(1, 6):
            forge.add(number, "open")
        # The listing is newest first; the third proposal read is cut short.
        order = sorted(forge.proposals, key=lambda n: forge.proposals[n]["updated"], reverse=True)
        forge.fail["reviews"] = lambda number: rate_limited() if number == order[2] else None
        harness = Harness({REPO: forge}, interval=WIDE)

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        self.assertEqual(harness.metrics.failures, ["rate_limited"])
        self.assertEqual(len(harness.sweep._cache), 2)
        del forge.fail["reviews"]
        forge.calls.clear()

        harness.sweep.run_once()

        # Only the three not yet read cost calls: reviews, view, commits each.
        self.assertEqual(forge.calls.count("reviews"), 3)
        self.assertEqual(len(harness.sweep._cache), 5)
        self.assertIsNotNone(harness.last()[1])

    def test_a_failing_transport_leaves_the_cache_intact(self):
        forge = FakeForge()
        forge.add(1, "merged")
        forge.add(2, "open")
        harness = Harness({REPO: forge})
        harness.sweep.run_once()
        self.assertEqual(len(harness.sweep._cache), 2)
        harness.sweep._transport_for = mock.Mock(side_effect=WorkspaceError("mint failed", status=502))

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        self.assertEqual(len(harness.sweep._cache), 2)
        self.assertEqual(harness.metrics.failures, ["forge"])
        self.assertEqual(len(harness.metrics.readings), 1)

        # A repository no longer managed still takes its records out.
        harness.sweep._managed = lambda: frozenset({OTHER_REPO})
        harness.sweep._registry.forges[OTHER_REPO] = FakeForge()
        harness.sweep._transport_for = lambda forge, repo: FakeTransport(forge)
        harness.sweep.run_once()
        self.assertEqual(harness.sweep._cache, {})

    def test_a_proposal_whose_updated_did_not_move_costs_no_detail_call(self):
        forge = FakeForge()
        forge.add(1, "merged")
        forge.add(2, "open")
        harness = Harness({REPO: forge})
        harness.sweep.run_once()
        forge.calls.clear()

        harness.sweep.run_once()

        self.assertEqual(forge.calls, ["list"])
        forge.proposals[2]["updated"] = "2027-01-01T00:00:00Z"
        forge.reviews[2] = [review("approved")]
        forge.calls.clear()

        harness.sweep.run_once()

        self.assertEqual(forge.calls, ["list", "reviews", "view", "commits"])
        self.assertEqual(harness.last()[1].touches, {Touch("review_approved", "human"): 1})

        # Within the walk bound, a proposal absent from the listing was deleted.
        del forge.proposals[1]
        harness.sweep.run_once()
        self.assertNotIn(("github.com", "acme/infra", 1), harness.sweep._cache)
        self.assertEqual(harness.last()[1].buckets["merged"][float("inf")], 0)

    def test_the_hourly_detail_budget_bounds_calls_per_sweep(self):
        forge = FakeForge()
        for number in range(1, 501):
            forge.add(number, "open")
        harness = Harness({REPO: forge})
        per_sweep = vcs_readings.VCS_READINGS_DETAIL_CALLS_PER_HOUR * vcs_readings.VCS_READINGS_TTL_SECONDS / 3600
        per_proposal = 3

        harness.sweep.run_once()
        first = forge.detail_calls()
        self.assertGreater(first, 0)
        self.assertLessEqual(first, per_sweep + per_proposal)

        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(forge.detail_calls(), 0, "no time has passed, so nothing has refilled")

        total = first
        for _ in range(15):
            harness.clock.now += vcs_readings.VCS_READINGS_TTL_SECONDS
            forge.calls.clear()
            harness.sweep.run_once()
            spent = forge.detail_calls()
            self.assertLessEqual(spent, per_sweep + per_proposal)
            total += spent
        # Sixteen sweeps across one hour spend the hour's refill plus the
        # bucket's starting share, and overshoot by at most one proposal.
        self.assertLessEqual(total, vcs_readings.VCS_READINGS_DETAIL_CALLS_PER_HOUR + per_sweep + per_proposal)

    def test_a_nameless_credential_leaves_the_other_repositories_whole(self):
        nameless = FakeForge(login="")
        nameless.add(1, "merged")
        refusing = FakeForge(login=IdentityUnknown("fake"))
        refusing.add(1, "merged")
        named = FakeForge()
        named.add(1, "merged")
        named.add(2, "open")
        harness = Harness(
            {REPO: nameless, OTHER_REPO: named, "fake:github.com/acme/third": refusing}
        )

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            harness.sweep.run_once()
            harness.sweep.run_once()

        outcomes, details = harness.last()
        self.assertEqual((outcomes.open, outcomes.merged, outcomes.closed), (1, 1, 0))
        self.assertIsNotNone(details)
        self.assertEqual(harness.metrics.failures, ["identity", "identity"])
        self.assertEqual(nameless.whoami_calls, 1)
        self.assertEqual(refusing.whoami_calls, 1)
        self.assertEqual(nameless.calls, [])
        self.assertEqual(len([line for line in logs.output if "cannot name itself" in line]), 1)

    def test_a_rate_limited_step_two_keeps_the_outcomes_reading_current(self):
        forge = FakeForge()
        forge.add(1, "merged")
        forge.add(2, "closed", closer={"actor": INSTALL_BARE, "bot": True})
        harness = Harness({REPO: forge})
        harness.sweep.run_once()
        self.assertEqual(harness.last()[1].closed_by, {"install": 1, "human": 0, "bot": 0})

        forge.proposals[1]["updated"] = "2027-01-01T00:00:00Z"
        forge.add(3, "open")
        forge.fail["view"] = rate_limited()
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        outcomes, details = harness.last()
        self.assertEqual((outcomes.open, outcomes.merged, outcomes.closed), (1, 1, 1))
        self.assertIsNone(details)
        self.assertEqual(harness.metrics.failures, ["rate_limited"])

        forge.fail["list"] = rate_limited()
        before = len(harness.metrics.readings)
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()
        self.assertEqual(len(harness.metrics.readings), before, "a rate-limited listing publishes nothing")
        self.assertEqual(harness.metrics.failures[-1], "rate_limited")

    def test_a_closed_proposal_reopened_has_no_closer_and_counts_open(self):
        forge = FakeForge()
        forge.add(1, "closed", closer={"actor": "erin", "bot": False})
        harness = Harness({REPO: forge})
        harness.sweep.run_once()
        outcomes, details = harness.last()
        self.assertEqual((outcomes.open, outcomes.closed), (0, 1))
        self.assertEqual(details.closed_by["human"], 1)

        forge.proposals[1]["state"] = "open"
        forge.proposals[1]["updated"] = "2027-01-01T00:00:00Z"
        forge.calls.clear()
        harness.sweep.run_once()

        outcomes, details = harness.last()
        self.assertEqual((outcomes.open, outcomes.closed), (1, 0))
        self.assertEqual(details.closed_by, {"install": 0, "human": 0, "bot": 0})
        self.assertNotIn("closer", forge.calls)
        record = harness.sweep._cache[("github.com", "acme/infra", 1)]
        self.assertIsInstance(record, ProposalRecord)
        self.assertEqual(record.closer, "")

    def test_a_proposal_past_the_commit_cap_counts_from_the_cap_with_detail_truncated(self):
        forge = FakeForge()
        forge.add(1, "merged", commits=[commit("dave", "dave@example.com")] * 300)
        harness = Harness({REPO: forge})

        harness.sweep.run_once()

        _, details = harness.last()
        self.assertEqual(details.touches, {Touch("commit", "human"): FakeForge.COMMIT_CAP})
        self.assertEqual(harness.metrics.failures, ["detail_truncated"])
        self.assertEqual(forge.calls.count("commits"), 3)

    def test_a_conversation_past_its_bound_counts_what_was_read_with_detail_truncated(self):
        forge = FakeForge()
        forge.add(1, "merged", reviews=[review("approved")], comments=[comment("issue"), comment("issue", author="bob")])
        forge.long_conversations.add(1)
        harness = Harness({REPO: forge})

        harness.sweep.run_once()

        _, details = harness.last()
        self.assertEqual(details.touches, {Touch("review_approved", "human"): 1, Touch("comment", "human"): 2})
        self.assertEqual(details.buckets["merged"][3.0], 1)
        self.assertEqual(harness.metrics.failures, ["detail_truncated"])

    def test_run_once_never_overlaps_itself(self):
        forge = FakeForge()
        forge.add(1, "open")
        forge.gate = threading.Event()
        harness = Harness({REPO: forge})
        first = threading.Thread(target=harness.sweep.run_once)
        first.start()
        self.assertTrue(forge.entered.wait(5))

        harness.sweep.run_once()

        self.assertEqual(len(forge.list_payloads), 1)
        forge.gate.set()
        first.join(5)
        self.assertFalse(first.is_alive())
        self.assertEqual(len(harness.metrics.readings), 1)

        thread = harness.sweep.start()
        try:
            self.assertTrue(thread.daemon)
            self.assertEqual(thread.name, "vcs-readings")
        finally:
            harness.sweep.stop()
            thread.join(5)


GiteaForge = next(cls for cls in providers.AVAILABLE if cls.name == "gitea")
GitHubForge = next(cls for cls in providers.AVAILABLE if cls.name == "github")
GitLabForge = next(cls for cls in providers.AVAILABLE if cls.name == "gitlab")
GITEA_PAGE_CLAMP = 50


def gitea_pr(number, merged=False, state="closed"):
    return {
        "number": number,
        "state": "open" if state == "open" else "closed",
        "merged": merged,
        "merged_at": "2026-10-04T14:20:45Z" if merged else None,
        "title": f"change {number}",
        "user": {"id": 7, "login": "kube-agents"},
        "head": {"ref": "x", "sha": "a" * 40, "repo": {"full_name": "acme/infra"}},
        "base": {"ref": "main"},
        "created_at": RECENT,
        "updated_at": f"2026-10-04T14:{number // 60:02d}:{number % 60:02d}Z",
        "closed_at": None,
    }


class ClampingGitea:
    """A Gitea API that serves at most `clamp` rows a page, whatever `limit` asks,
    and pages by the clamped size, as a stock `MAX_RESPONSE_ITEMS` does."""

    def __init__(self, nodes, clamp=GITEA_PAGE_CLAMP):
        self.nodes = sorted(nodes, key=lambda n: n["updated_at"], reverse=True)
        self.clamp = clamp
        self.pages: list[int] = []

    def whoami(self):
        return "kube-agents"

    def api(self, method, route, *, params=None, with_headers=False, **_):
        params = params or {}
        if route == "user":
            return {"id": 7, "login": "kube-agents"}
        if route == "repos/acme/infra/pulls":
            size = min(params["limit"], self.clamp)
            page = params["page"]
            self.pages.append(page)
            rows = self.nodes[(page - 1) * size : page * size]
            return rows, {"x-total-count": str(len(self.nodes))}
        prefix, _, number = route.rpartition("/")
        if prefix == "repos/acme/infra/pulls" and number.isdigit():
            return next(node for node in self.nodes if node["number"] == int(number))
        # Step 2: every proposal has no reviews, comments, commits or events.
        if with_headers:
            return [], {}
        return []


class GitHubSearch:
    """GitHub's search route over a fixed set of the install's proposals."""

    def __init__(self, count=3, incomplete=False):
        self.items = [
            {
                "number": n,
                "state": "open",
                "user": {"login": INSTALL, "type": "Bot"},
                "created_at": RECENT,
                "updated_at": f"2026-10-04T14:20:{n:02d}Z",
                "closed_at": None,
                "pull_request": {"merged_at": None},
            }
            for n in range(1, count + 1)
        ]
        self.incomplete = incomplete
        self.routes: list[str] = []

    def whoami(self):
        return INSTALL

    def api(self, method, route, *, params=None, **_):
        self.routes.append(route)
        if route == "search/issues":
            return {"total_count": len(self.items), "incomplete_results": self.incomplete, "items": self.items}
        prefix, _, number = route.rpartition("/")
        if prefix == "repos/acme/infra/pulls" and number.isdigit():
            return {**self.items[int(number) - 1], "head": {}, "base": {}}
        return []


def real_forge_sweep(forge, transport, repo, **kwargs):
    metrics = FakeMetrics()
    sweep = ReadingsSweep(
        registry=FakeRegistry({repo: forge}),
        transport_for=lambda f, r: transport,
        metrics=metrics,
        managed_repositories=lambda: frozenset({repo}),
        clock=kwargs.pop("clock", FakeClock()),
        interval=WIDE,
        **kwargs,
    )
    return sweep, metrics


class ListingCompletenessTest(unittest.TestCase):
    def test_a_clamping_gitea_with_more_than_a_hundred_proposals_is_read_whole(self):
        nodes = [gitea_pr(n, merged=n % 4 == 0) for n in range(1, 121)]
        api = ClampingGitea(nodes)
        forge = GiteaForge("gitea.example.com", "/nonexistent/token", label="gitea")
        sweep, metrics = real_forge_sweep(forge, api, GITEA_REPO)

        sweep.run_once()

        self.assertEqual([1, 2, 3], api.pages)
        outcomes, _ = metrics.readings[-1]
        self.assertEqual((0, 30, 90), (outcomes.open, outcomes.merged, outcomes.closed))
        self.assertEqual(120, len([k for k in sweep._cache if k[:2] == ("gitea.example.com", "acme/infra")]))
        self.assertEqual([], metrics.failures)

    def test_a_clamping_gitea_that_ignores_the_page_ends_the_walk_as_short(self):
        # A server or proxy that ignores `page` serves page 1 again and again;
        # the walk must end, short, rather than ask forever for a total it
        # never reaches.
        nodes = [gitea_pr(n) for n in range(1, 121)]
        api = ClampingGitea(nodes)
        serve = api.api

        def ignoring_page(method, route, *, params=None, **kwargs):
            if route == "repos/acme/infra/pulls":
                params = {**params, "page": 1}
            return serve(method, route, params=params, **kwargs)

        api.api = ignoring_page
        forge = GiteaForge("gitea.example.com", "/nonexistent/token", label="gitea")
        sweep, metrics = real_forge_sweep(forge, api, GITEA_REPO)

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            sweep.run_once()

        # Two pages a walk, the second adding nothing; walked twice.
        self.assertEqual(4, len(api.pages))
        self.assertEqual([], metrics.readings)
        self.assertEqual(["forge"], metrics.failures)
        self.assertEqual({}, sweep._cache)

    def test_a_clamped_walk_stops_at_a_page_ceiling(self):
        # Each page adds one new proposal under a total it never reaches: the
        # proposal bound alone would allow a thousand pages.
        forge = FakeForge(clamp=50)
        for number in range(1, 2001):
            forge.add(number, "merged", updated=f"2026-01-01T00:00:00Z{number:05d}")
        served = []

        def one_new_a_page(method_page):
            served.append(method_page)

        forge.before_page = one_new_a_page
        original = forge.proposal_list_by_author

        def listing(api, repo, payload):
            answer = original(api, repo, payload)
            # Page n repeats page 1's proposals but one, which is new.
            first = original(api, repo, {**payload, "page": 1})["proposals"]
            answer["proposals"] = first[:-1] + answer["proposals"][:1]
            return answer

        forge.proposal_list_by_author = listing
        harness = Harness({REPO: forge}, interval=WIDE)

        harness.sweep.run_once()

        ceiling = -(-vcs_readings.VCS_READINGS_MAX_PROPOSALS_GITEA // 50) + vcs_readings.VCS_READINGS_CLAMPED_PAGE_SLACK
        self.assertLessEqual(len(served), 2 * ceiling)
        self.assertEqual(["truncated"], harness.metrics.failures)

    def test_an_incomplete_page_ends_the_walk_at_once(self):
        search = GitHubSearch(count=150, incomplete=True)
        pages = []
        serve = search.api

        def paged(method, route, *, params=None, **kwargs):
            if route == "search/issues" and params and "page" in params:
                pages.append(params["page"])
                answer = serve(method, route, params=params, **kwargs)
                start = (params["page"] - 1) * 99
                return {**answer, "items": answer["items"][start : start + 99]}
            return serve(method, route, params=params, **kwargs)

        search.api = paged
        forge = GitHubForge(refresh=mock.Mock())
        sweep, metrics = real_forge_sweep(forge, search, GITHUB_REPO)

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            sweep.run_once()

        self.assertEqual([1, 1], pages)
        self.assertEqual(["forge"], metrics.failures)

    def test_a_listing_that_shifts_mid_walk_is_walked_again(self):
        forge = FakeForge()
        for number in range(1, 151):
            forge.add(number, "merged", updated=f"2026-01-01T00:00:00Z{number:05d}")
        shifts = []

        def shift(page):
            # Between pages 1 and 2 of the first walk, the newest proposal on
            # page 2 updates and moves to page 1, which has already been read.
            if page == 2 and not shifts:
                order = sorted(forge.proposals.values(), key=lambda p: p["updated"], reverse=True)
                moved = order[100]
                moved["updated"] = "2027-01-01T00:00:00Z"
                shifts.append(moved["number"])

        forge.before_page = shift
        harness = Harness({REPO: forge}, interval=WIDE)

        harness.sweep.run_once()

        self.assertEqual(1, len(shifts))
        self.assertEqual(5, forge.calls.count("list"), "the short walk of three pages is walked once more, in two")
        outcomes, _ = harness.last()
        self.assertEqual(150, outcomes.merged)
        self.assertEqual([], harness.metrics.failures)

    def test_a_listing_short_on_every_walk_publishes_no_outcomes_reading(self):
        forge = FakeForge()
        for number in range(1, 151):
            forge.add(number, "merged", updated=f"2026-01-01T00:00:00Z{number:05d}")
        bump = iter(range(10_000, 20_000))

        def shift(page):
            if page == 2:
                order = sorted(forge.proposals.values(), key=lambda p: p["updated"], reverse=True)
                order[100]["updated"] = f"2027-01-01T00:00:00Z{next(bump)}"

        forge.before_page = shift
        harness = Harness({REPO: forge}, interval=WIDE)

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        self.assertEqual([], harness.metrics.readings)
        self.assertEqual(["forge"], harness.metrics.failures)
        self.assertEqual(0, forge.detail_calls())

    def test_an_incomplete_github_search_publishes_no_outcomes_reading(self):
        search = GitHubSearch(incomplete=True)
        forge = GitHubForge(refresh=mock.Mock())
        sweep, metrics = real_forge_sweep(forge, search, GITHUB_REPO)

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            sweep.run_once()

        self.assertEqual([], metrics.readings)
        self.assertEqual(["forge"], metrics.failures)

        search.incomplete = False
        sweep.run_once()
        outcomes, details = metrics.readings[-1]
        self.assertEqual(3, outcomes.open)
        self.assertIsNotNone(details)
        self.assertEqual(["forge"], metrics.failures)


class SearchPacingTest(unittest.TestCase):
    def test_sixty_github_searches_are_paced_to_the_per_minute_rate(self):
        clock = FakeClock()
        sleeps: list[float] = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock.now += seconds

        stamps: list[float] = []
        search = GitHubSearch()
        original = search.api

        def api(method, route, **kwargs):
            if route == "search/issues":
                stamps.append(clock.now)
            return original(method, route, **kwargs)

        search.api = api
        forge = GitHubForge(refresh=mock.Mock())
        sweep, _ = real_forge_sweep(forge, search, GITHUB_REPO, clock=clock, sleep=sleep)
        bound = sweep._bind(GITHUB_REPO)

        for _ in range(60):
            bound.api("GET", "search/issues", params={})
        for _ in range(30):
            bound.api("GET", "repos/acme/infra/pulls/1/reviews")

        rate = vcs_readings.VCS_READINGS_SEARCH_CALLS_PER_MINUTE
        self.assertEqual(25, rate)
        self.assertTrue(sleeps, "sixty searches in one burst never waited")
        self.assertEqual(60, len(stamps))
        for i in range(len(stamps) - rate):
            self.assertGreaterEqual(stamps[i + rate] - stamps[i], 60, f"more than {rate} searches inside one minute at {i}")
        # The first minute's share goes out at once; only the overflow waits.
        self.assertEqual(stamps[:rate], [stamps[0]] * rate)
        self.assertLessEqual(len(sleeps), 60 - rate)

    def test_a_forge_without_a_search_route_is_never_paced(self):
        sleeps: list[float] = []
        forge = FakeForge()
        harness_clock = FakeClock()
        sweep, _ = real_forge_sweep(forge, FakeTransport(forge), REPO, clock=harness_clock, sleep=sleeps.append)
        bound = sweep._bind(REPO)
        for _ in range(60):
            bound.api("GET", "search/issues")
        self.assertEqual([], sleeps)


QuotaReading = providers.QuotaReading
QUOTA_LIMIT = 5000
# The fake clock starts at 1000; the forge says its quota resets 900s on.
QUOTA_RESET = 1900.0
PER_PROPOSAL = 3  # reviews, view, commits for a proposal that is not closed


class BareTransport(FakeTransport):
    """A transport with no quota at all, as before #4615."""

    quota = None


def proposals_forge(count, quota=None):
    forge = FakeForge()
    for number in range(1, count + 1):
        forge.add(number, "open")
    forge.quota = quota
    return forge


class QuotaPacingTest(unittest.TestCase):
    """#4615: step 2 paces on the quota the forge reports, under the hourly budget."""

    def test_the_floor_is_a_tenth_of_the_limit_and_never_under_three_hundred(self):
        self.assertEqual(500, vcs_readings.quota_floor(5000))
        self.assertEqual(300, vcs_readings.quota_floor(1000))
        self.assertEqual(300, vcs_readings.quota_floor(None))
        self.assertEqual(1500, vcs_readings.quota_floor(15000))

    def test_the_floor_never_takes_more_than_half_a_small_limit(self):
        self.assertEqual(300, vcs_readings.quota_floor(600))
        self.assertEqual(200, vcs_readings.quota_floor(400))
        self.assertEqual(150, vcs_readings.quota_floor(300))
        self.assertEqual(0, vcs_readings.quota_floor(1))

    def test_a_small_reported_limit_leaves_step_two_room(self):
        # A fresh window on a forge configured for 300 calls: nothing spent.
        forge = proposals_forge(5, QuotaReading(300, 300, QUOTA_RESET))
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual(5 * PER_PROPOSAL, forge.detail_calls())
        self.assertIsNotNone(harness.last()[1])
        self.assertEqual([], harness.metrics.failures)

    def test_step_two_stops_at_the_floor_and_records_quota_floor(self):
        for quota in (QuotaReading(QUOTA_LIMIT, 500, QUOTA_RESET), QuotaReading(None, 300, QUOTA_RESET)):
            with self.subTest(quota=quota):
                forge = proposals_forge(5, quota)
                harness = Harness({REPO: forge}, interval=WIDE)

                with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
                    harness.sweep.run_once()

                self.assertEqual(0, forge.detail_calls())
                outcomes, details = harness.last()
                self.assertEqual(5, outcomes.open, "step 1 is not paced on the quota")
                self.assertIsNone(details)
                self.assertEqual(["quota_floor"], harness.metrics.failures)
                self.assertTrue(any("paused" in line for line in logs.output))

    def test_the_first_quota_reading_for_a_scope_is_logged_once(self):
        forge = proposals_forge(5, QuotaReading(QUOTA_LIMIT, 4000, QUOTA_RESET))
        harness = Harness({REPO: forge}, interval=WIDE)

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            harness.sweep.run_once()
            harness.sweep.run_once()

        paced = [line for line in logs.output if "pace on" in line]
        self.assertEqual(1, len(paced), logs.output)
        self.assertIn(f"limit={QUOTA_LIMIT} remaining=4000 floor=500", paced[0])

    def test_one_call_above_the_floor_proceeds(self):
        for quota in (QuotaReading(QUOTA_LIMIT, 501, QUOTA_RESET), QuotaReading(None, 301, QUOTA_RESET)):
            with self.subTest(quota=quota):
                forge = proposals_forge(5, quota)
                harness = Harness({REPO: forge}, interval=WIDE)
                harness.sweep.run_once()
                self.assertEqual(5 * PER_PROPOSAL, forge.detail_calls())
                self.assertIsNotNone(harness.last()[1])
                self.assertEqual([], harness.metrics.failures)

    def test_step_two_stops_mid_sweep_when_its_own_calls_reach_the_floor(self):
        left = [520]

        def spending(route):
            left[0] -= 1
            return QuotaReading(QUOTA_LIMIT, left[0], QUOTA_RESET)

        forge = proposals_forge(20, spending)
        harness = Harness({REPO: forge}, interval=WIDE)
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()

        # The listing leaves 519; seven proposals at three calls take it to 498.
        self.assertEqual(7 * PER_PROPOSAL, forge.detail_calls())
        self.assertEqual(["quota_floor"], harness.metrics.failures)
        self.assertEqual(7, len(harness.sweep._cache))

    def test_a_paused_host_resumes_once_the_reset_passes(self):
        forge = proposals_forge(5, QuotaReading(QUOTA_LIMIT, 100, QUOTA_RESET))
        harness = Harness({REPO: forge}, interval=WIDE)
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls())

        # The forge reports nothing now, and the next sweep's fresh transport
        # knows no quota: the pause the sweep remembered holds to the reset.
        forge.quota = None
        harness.clock.now = QUOTA_RESET - 1
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls())
        self.assertEqual(["quota_floor", "quota_floor"], harness.metrics.failures)

        harness.clock.now = QUOTA_RESET
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(5 * PER_PROPOSAL, forge.detail_calls())
        self.assertIsNotNone(harness.last()[1])
        self.assertEqual(["quota_floor", "quota_floor"], harness.metrics.failures)

    def test_an_at_floor_reading_whose_reset_has_passed_does_not_stop_step_two(self):
        harness_reset = 999.0  # the fake clock starts at 1000
        forge = proposals_forge(5, QuotaReading(QUOTA_LIMIT, 100, harness_reset))
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual(5 * PER_PROPOSAL, forge.detail_calls())
        self.assertIsNotNone(harness.last()[1])
        self.assertEqual([], harness.metrics.failures)

    def test_a_pause_lasts_at_most_an_hour_whatever_reset_the_forge_reports(self):
        # A reset in milliseconds, not seconds: decades away if taken as is.
        forge = proposals_forge(5, QuotaReading(QUOTA_LIMIT, 100, 1767225600000.0))
        harness = Harness({REPO: forge}, interval=WIDE)
        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls())
        self.assertTrue(any("resets in 3600s" in line for line in logs.output), logs.output)

        forge.quota = None
        start = harness.clock.now
        harness.clock.now = start + vcs_readings.VCS_READINGS_MAX_PAUSE_SECONDS - 1
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls(), "still inside the hour")

        harness.clock.now = start + vcs_readings.VCS_READINGS_MAX_PAUSE_SECONDS
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(5 * PER_PROPOSAL, forge.detail_calls())

    def test_above_the_floor_the_hourly_budget_is_still_the_ceiling(self):
        forge = proposals_forge(500, QuotaReading(QUOTA_LIMIT, 4000, QUOTA_RESET))
        harness = Harness({REPO: forge})
        per_sweep = vcs_readings.VCS_READINGS_DETAIL_CALLS_PER_HOUR * vcs_readings.VCS_READINGS_TTL_SECONDS / 3600

        harness.sweep.run_once()
        first = forge.detail_calls()
        self.assertGreater(first, 0)
        self.assertLessEqual(first, per_sweep + PER_PROPOSAL)

        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls(), "plenty of quota, but the budget has not refilled")
        self.assertEqual(["warming", "warming"], harness.metrics.failures)

    def test_an_unknown_quota_paces_exactly_as_before(self):
        def run(quota, transport=FakeTransport):
            forge = proposals_forge(300, quota)
            harness = Harness({REPO: forge})
            harness.sweep._transport_for = lambda f, repo: transport(f)
            for _ in range(6):
                harness.sweep.run_once()
                harness.clock.now += vcs_readings.VCS_READINGS_TTL_SECONDS
            return forge.calls, harness.metrics.failures, len(harness.sweep._cache)

        before = run(None, BareTransport)
        self.assertGreater(before[2], 0)
        for quota in (None, QuotaReading(QUOTA_LIMIT, None, QUOTA_RESET), QuotaReading(None, None, None)):
            with self.subTest(quota=quota):
                self.assertEqual(before, run(quota))

    def test_a_rate_limited_step_two_with_the_quota_spent_pauses_until_the_reset(self):
        forge = proposals_forge(3)
        forge.quota = lambda route: QuotaReading(QUOTA_LIMIT, 0, QUOTA_RESET) if route == "reviews" else None
        forge.fail["reviews"] = rate_limited()
        harness = Harness({REPO: forge}, interval=WIDE)
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        self.assertEqual(["rate_limited"], harness.metrics.failures)
        self.assertEqual(1, forge.detail_calls())

        # The listing reports no core quota (GitHub's search has its own), so
        # only the pause keeps the next sweep from failing again.
        del forge.fail["reviews"]
        forge.quota = None
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls())
        self.assertEqual(["rate_limited", "quota_floor"], harness.metrics.failures)

        harness.clock.now = QUOTA_RESET
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(3 * PER_PROPOSAL, forge.detail_calls())
        self.assertIsNotNone(harness.last()[1])

    def test_one_github_owners_spent_quota_pauses_only_that_owners_repositories(self):
        # The sweep token is minted per owner, from that owner's installation.
        spent = proposals_forge(3, QuotaReading(QUOTA_LIMIT, 10, QUOTA_RESET))
        healthy = proposals_forge(3)
        for forge in (spent, healthy):
            forge.quota_scope = GitHubForge.quota_scope
        harness = Harness(
            {"fake:github.com/acme/infra": spent, "fake:github.com/zeta/apps": healthy}, interval=WIDE
        )
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        self.assertEqual(0, spent.detail_calls())
        self.assertEqual(3 * PER_PROPOSAL, healthy.detail_calls())
        self.assertEqual(["quota_floor"], harness.metrics.failures)

        # The next sweep: still only the spent owner is paused.
        spent.quota = None
        spent.calls.clear()
        healthy.proposals[1]["updated"] = "2027-01-01T00:00:00Z"
        healthy.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(0, spent.detail_calls())
        self.assertEqual(PER_PROPOSAL, healthy.detail_calls())

    def test_a_gitlab_hosts_spent_quota_pauses_every_repository_on_it(self):
        spent = proposals_forge(3, QuotaReading(QUOTA_LIMIT, 10, QUOTA_RESET))
        other = proposals_forge(3)
        for forge in (spent, other):
            forge.hosts = ("gitlab.example.com",)
            forge.quota_scope = GitLabForge.quota_scope
        harness = Harness(
            {"fake:gitlab.example.com/acme/a": spent, "fake:gitlab.example.com/zeta/b": other}, interval=WIDE
        )
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        self.assertEqual(0, spent.detail_calls())
        self.assertEqual(0, other.detail_calls(), "one static token, one quota for the host")
        self.assertEqual(["quota_floor", "quota_floor"], harness.metrics.failures)

    def test_the_reset_is_compared_against_the_wall_clock_not_the_monotonic_one(self):
        wall = FakeClock()
        wall.now = 1_767_225_600.0
        reset = wall.now + 900
        forge = proposals_forge(3, QuotaReading(QUOTA_LIMIT, 10, reset))
        harness = Harness({REPO: forge}, interval=WIDE, wall_clock=wall)
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls())

        # Far along the monotonic clock, but the wall clock is short of the reset.
        forge.quota = None
        harness.clock.now += 10 * reset
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(0, forge.detail_calls())

        # The wall clock passes the reset; the monotonic one does not move.
        wall.now = reset
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(3 * PER_PROPOSAL, forge.detail_calls())

    def test_a_throttle_with_quota_left_pauses_nothing(self):
        forge = proposals_forge(3)
        forge.quota = lambda route: QuotaReading(QUOTA_LIMIT, 4000, QUOTA_RESET) if route == "reviews" else None
        forge.fail["reviews"] = rate_limited()
        harness = Harness({REPO: forge}, interval=WIDE)
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        del forge.fail["reviews"]
        forge.calls.clear()
        harness.sweep.run_once()
        self.assertEqual(3 * PER_PROPOSAL, forge.detail_calls())
        self.assertEqual(["rate_limited"], harness.metrics.failures)


class SweepTimerTest(unittest.TestCase):
    def _loop_once(self, harness, run_once):
        waits: list[float] = []

        def wait(timeout):
            waits.append(timeout)
            harness.sweep._stop.set()
            return True

        harness.sweep.run_once = run_once
        harness.sweep._stop.wait = wait
        harness.sweep._loop()
        return waits

    def test_a_failed_attempt_waits_the_same_interval_as_a_successful_one(self):
        forge = FakeForge()
        forge.add(1, "open")
        interval = 123.0
        harness = Harness({REPO: forge}, interval=interval)

        ran = mock.Mock(side_effect=RuntimeError("the attempt fell over"))
        with self.assertLogs(LOGGER_NAME, level="ERROR"):
            failed = self._loop_once(harness, ran)
        self.assertEqual([interval], failed)
        ran.assert_called_once_with()

        harness.sweep._stop.clear()
        forge.fail["list"] = rate_limited()
        attempt = ReadingsSweep.run_once.__get__(harness.sweep)
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            refused = self._loop_once(harness, attempt)
        self.assertEqual([interval], refused)
        self.assertEqual(["rate_limited"], harness.metrics.failures)

        harness.sweep._stop.clear()
        del forge.fail["list"]
        succeeded = self._loop_once(harness, attempt)
        self.assertEqual([interval], succeeded)
        self.assertEqual(1, len(harness.metrics.readings))


class SweepIdentityTest(unittest.TestCase):
    def test_the_sweeps_login_comes_from_the_sweep_transport_not_binding_whoami(self):
        import credential_proxy
        import vcs_broker
        from test_credential_proxy import _SweepExecutor
        from test_providers_http_transport import Opener

        github = next(cls for cls in providers.AVAILABLE if cls.name == "github")
        # Recorded, not raising: `BrokeredCredential.ensure` swallows a
        # refresh's exception, so only the call record can show none was made.
        refresh = mock.Mock()
        forge = github(refresh=refresh)
        executor = _SweepExecutor()
        opener = Opener({"data": {"viewer": {"login": INSTALL}}})
        sweep = ReadingsSweep(
            registry=FakeRegistry({GITHUB_REPO: forge}),
            transport_for=lambda f, r: credential_proxy.sweep_transport_for(executor, f, r, opener=opener),
            metrics=FakeMetrics(),
            managed_repositories=lambda: frozenset({GITHUB_REPO}),
            app_credential=credential_proxy.sweep_app_credential,
        )

        with mock.patch.object(vcs_broker.Binding, "whoami", side_effect=AssertionError("Binding.whoami")):
            sweep._bind(GITHUB_REPO)
            self.assertEqual(INSTALL, sweep._login(GITHUB_REPO))

        (request,) = opener.requests
        self.assertEqual("https://api.github.com/graphql", request.full_url)
        self.assertEqual("Bearer ghs_sweep_1", request.get_header("Authorization"))
        self.assertEqual({"author": "app/kube-agents"}, sweep._author_payload(GITHUB_REPO))
        refresh.assert_not_called()

    def test_a_configured_identity_names_the_install_with_no_transport_call(self):
        # A Bitbucket access token cannot call the current-user route, so the
        # administrator configures the account's uuid; the sweep must read it
        # as the broker's verbs do, or the readings are off for the forge.
        bitbucket = next(cls for cls in providers.AVAILABLE if cls.name == "bitbucket")
        uuid = "{096cc724-0f87-4779-b7ba-d479a9f67ade}"
        forge = bitbucket(token_path="/nonexistent/token", identity=uuid)
        transport = mock.Mock()
        sweep = ReadingsSweep(
            registry=FakeRegistry({"bitbucket:bitbucket.org/acme/infra": forge}),
            transport_for=lambda f, r: transport,
            metrics=FakeMetrics(),
            managed_repositories=lambda: frozenset({"bitbucket:bitbucket.org/acme/infra"}),
        )
        sweep._bind("bitbucket:bitbucket.org/acme/infra")
        self.assertEqual(uuid, sweep._login("bitbucket:bitbucket.org/acme/infra"))
        transport.whoami.assert_not_called()

    def test_an_app_credential_is_searched_as_app_slug_with_or_without_the_marking(self):
        # The credential's kind is the primary signal: GraphQL `viewer` may name
        # an App installation without the `[bot]` marking.
        for login in (INSTALL, INSTALL_BARE):
            with self.subTest(login=login):
                forge = FakeForge(login=login)
                forge.add(1, "open", author=INSTALL_BARE)
                harness = Harness({REPO: forge}, app_credential=lambda f: True)
                harness.sweep.run_once()
                self.assertEqual("app/kube-agents", forge.list_payloads[0]["author"])

        # Not an App: the bare login, unless the marking says otherwise.
        for login, author in ((INSTALL_BARE, INSTALL_BARE), (INSTALL, "app/kube-agents")):
            with self.subTest(login=login, app=False):
                forge = FakeForge(login=login)
                forge.add(1, "open", author=INSTALL_BARE)
                harness = Harness({REPO: forge}, app_credential=lambda f: False)
                harness.sweep.run_once()
                self.assertEqual(author, forge.list_payloads[0]["author"])


class PureFunctionTest(unittest.TestCase):
    def test_bucket_counts_are_cumulative_with_inf_last(self):
        counts = bucket_counts([0, 0, 1, 4, 30])
        self.assertEqual(list(counts), list(vcs_readings.VCS_READINGS_BUCKETS))
        self.assertEqual(counts[0.0], 2)
        self.assertEqual(counts[3.0], 3)
        self.assertEqual(counts[5.0], 4)
        self.assertEqual(counts[21.0], 4)
        self.assertEqual(counts[math.inf], 5)




class ManagedKeyTest(unittest.TestCase):
    """The managed list keys repositories as `provider:host/path`; the registry
    takes `host/path`. The sweep's first live run on a GitHub install failed
    every attempt with `ForgeUnsupported` because the key went to the registry
    whole, and the provider read as a host no forge serves."""

    def test_a_managed_key_is_resolved_by_its_host_and_path(self):
        harness = Harness({REPO: FakeForge()}, interval=WIDE)
        harness.sweep.run_once()
        outcomes, _ = harness.last()
        self.assertIsNotNone(outcomes)
        self.assertEqual([], harness.metrics.failures)

    def test_a_key_registered_as_another_provider_admits_nothing(self):
        # The host resolves to the fake forge, whose provider is `fake`, and
        # the entry says `github`: refused with the failure counted, no reading.
        forge = FakeForge()
        forge.add(1, "merged")
        harness = Harness({"github:github.com/acme/infra": forge}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual(["forge"], harness.metrics.failures)
        self.assertEqual([], harness.metrics.readings)
        self.assertEqual([], forge.calls)


class TallyAndUnsupportedTest(unittest.TestCase):
    def _truncated_forge(self, tally):
        forge = FakeForge(host="gitea.example.com", login="kube-agents", clamp=50, splits=True, http_user=True)
        for number in range(1, 1102):
            forge.add(number, "merged", updated=f"2026-01-01T00:00:00Z{number:05d}")
        forge.proposal_tally = tally
        return forge

    def test_a_failed_tally_withholds_the_outcomes_reading_only(self):
        def tally(api, repo, payload):
            raise WorkspaceError("search down", status=502, code="FORGE_CALL_FAILED")

        forge = self._truncated_forge(tally)
        harness = Harness({GITEA_REPO.replace("gitea:", "fake:"): forge}, interval=WIDE)
        harness.sweep.run_once()
        outcomes, details = harness.last()
        self.assertIsNone(outcomes)
        self.assertIsNotNone(details, "the details reading is published from the listing the tally did not touch")
        self.assertEqual(["truncated", "forge"], harness.metrics.failures)

    def test_a_failed_tally_keeps_its_reason_beside_warming(self):
        # Under the default interval the budget warms about nine proposals a
        # sweep, so a repository past the bound warms for many sweeps; the
        # tally's failure stays the reason the outcomes reading is withheld.
        def tally(api, repo, payload):
            raise WorkspaceError("search down", status=502, code="FORGE_CALL_FAILED")

        forge = self._truncated_forge(tally)
        harness = Harness({GITEA_REPO.replace("gitea:", "fake:"): forge})
        harness.sweep.run_once()
        self.assertEqual(["truncated", "forge", "warming"], harness.metrics.failures)
        self.assertEqual([], harness.metrics.readings)

    def test_a_forge_that_does_not_serve_the_sweep_withholds_the_readings_each_sweep(self):
        # The design's rule: a repository the forge cannot serve is a failed
        # required repository, so no sum is published without it, every sweep.
        served = FakeForge()
        served.add(1, "merged")
        refusing = FakeForge()

        def refuse(api, repo, payload):
            raise vcs_readings.ForgeUnsupported("fake does not serve `proposal-list-by-author`")

        refusing.proposal_list_by_author = refuse
        harness = Harness({REPO: served, OTHER_REPO: refusing}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual([], harness.metrics.readings)
        self.assertEqual(["forge"], harness.metrics.failures)
        harness.sweep.run_once()
        self.assertEqual(["forge", "forge"], harness.metrics.failures, "attempted again every sweep")
        self.assertEqual([], harness.metrics.readings)


class MalformedListingTest(unittest.TestCase):
    def test_a_listed_proposal_with_no_number_fails_that_repository_and_not_the_sweep(self):
        # One such item used to raise out of `run_once` before any failure was
        # counted; it is a forge failure of that repository, and the other
        # repositories are still attempted.
        broken = FakeForge()
        broken.add(1, "merged")
        listed = broken.proposal_list_by_author

        def nulled(api, repo, payload):
            answer = listed(api, repo, payload)
            for item in answer["proposals"]:
                item["number"] = None
            return answer

        broken.proposal_list_by_author = nulled
        other = FakeForge()
        other.add(2, "merged")
        harness = Harness({REPO: broken, OTHER_REPO: other}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual(["forge"], harness.metrics.failures)
        self.assertEqual([], harness.metrics.readings, "all or nothing: the sum is withheld")
        self.assertIn("list", other.calls, "the other repository was still attempted")


class TallyWithOpenTest(unittest.TestCase):
    def test_open_is_the_remainder_of_the_one_count(self):
        self.assertEqual({"merged": 5, "closed": 1, "total": 8, "open": 2}, providers.tally_with_open({"merged": 5, "closed": 1, "total": 8}))

    def test_a_count_that_straddled_a_merge_is_clamped_at_zero(self):
        # merged and closed each counted a proposal that merged between the
        # requests; the remainder would be -1 and a gauge never goes negative.
        self.assertEqual(0, providers.tally_with_open({"merged": 2, "closed": 1, "total": 2})["open"])


class GitHubTallyTest(unittest.TestCase):
    def test_the_tally_adds_the_unqualified_count_as_total(self):
        forge = GitHubForge(refresh=mock.Mock())
        queries = []

        def api(method, path, params=None, **kwargs):
            queries.append(params["q"])
            counts = {"is:open": 2, "is:merged": 5, "is:unmerged is:closed": 1}
            total = next((v for k, v in counts.items() if params["q"].endswith(" " + k)), 8)
            return {"total_count": total, "incomplete_results": False, "items": []}

        answer = forge.proposal_tally(api, "acme/infra", {"author": "app/kube-agents"})
        self.assertEqual({"open": 2, "merged": 5, "closed": 1, "total": 8}, answer)
        self.assertEqual(3, len(queries), "merged, closed and the one count; open is derived, not searched")
        self.assertFalse(queries[-1].endswith(" "), "the unqualified query carries no trailing space")


def refused(code, status=403):
    return WorkspaceError("refused", status=status, code=code)


class ForgeHealthTest(unittest.TestCase):
    """What each sweep says of the providers its managed repositories live on."""

    def health(self, harness):
        """The last sweep's report as {provider: {state: repositories}}."""
        return {f.provider: dict(f.repositories) for f in harness.metrics.forge_health[-1]}

    def test_a_provider_whose_repositories_all_answer_is_connected(self):
        forge = FakeForge()
        forge.add(1, "open")
        harness = Harness({REPO: forge, OTHER_REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        (report,) = harness.metrics.forge_health[-1]
        self.assertEqual("fake", report.provider)
        self.assertEqual((("ok", 2),), report.repositories)
        self.assertTrue(report.connected)

    def test_a_report_names_a_provider_and_carries_no_host(self):
        """A host is text from configuration or from a managed key: it is not a closed vocabulary."""
        self.assertEqual(
            ["provider", "repositories", "checked_at"],
            [field.name for field in dataclasses.fields(vcs_readings.ForgeHealth)],
        )

    def test_each_refusal_code_is_its_connection_state(self):
        cases = {
            "FORGE_UNAUTHENTICATED": "unauthorized",
            "FORGE_FORBIDDEN": "unauthorized",
            "FORGE_CREDENTIAL_UNAVAILABLE": "unauthorized",
            "FORGE_NOT_FOUND": "not_found",
            "FORGE_UNAVAILABLE": "unreachable",
            "FORGE_CALL_FAILED": "unreachable",
            "FORGE_TLS_UNTRUSTED": "unreachable",
            "UPSTREAM_TIMEOUT": "unreachable",
            "FORGE_RATE_LIMITED": "rate_limited",
            "FORGE_CONFLICT": "other",
        }
        for code, state in cases.items():
            with self.subTest(code=code):
                self.assertEqual(state, vcs_readings.connection_state(refused(code)))
        self.assertEqual("unauthorized", vcs_readings.connection_state(PermissionError("not managed")))
        self.assertEqual("unreachable", vcs_readings.connection_state(TimeoutError("timed out")))
        self.assertEqual("unreachable", vcs_readings.connection_state(ConnectionRefusedError()))
        self.assertEqual("other", vcs_readings.connection_state(RuntimeError("bug")))
        self.assertEqual("other", vcs_readings.connection_state(vcs_readings.ForgeUnsupported("no")))

    def test_a_refused_credential_makes_the_provider_not_connected(self):
        forge = FakeForge()
        forge.fail["list"] = refused("FORGE_UNAUTHENTICATED", status=401)
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        (report,) = harness.metrics.forge_health[-1]
        self.assertEqual((("unauthorized", 1),), report.repositories)
        self.assertFalse(report.connected)

    def test_one_failing_repository_among_several_is_counted_beside_the_ones_that_answer(self):
        good = FakeForge()
        good.add(1, "merged")
        bad = FakeForge()
        bad.fail["list"] = refused("FORGE_NOT_FOUND", status=404)
        harness = Harness({REPO: good, OTHER_REPO: bad}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual({"fake": {"not_found": 1, "ok": 1}}, self.health(harness))
        self.assertFalse(harness.metrics.forge_health[-1][0].connected)

    def test_two_providers_are_reported_apart(self):
        github = FakeForge()
        github.add(1, "open")
        gitea = FakeForge(host="gitea.example.com", http_user=True)
        gitea.name = "gitea"
        gitea.fail["list"] = refused("FORGE_UNAVAILABLE", status=503)
        harness = Harness({REPO: github, GITEA_REPO: gitea}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual({"fake": {"ok": 1}, "gitea": {"unreachable": 1}}, self.health(harness))

    def test_two_hosts_of_one_provider_are_counted_together(self):
        cloud = FakeForge(host="gitea.com", http_user=True)
        cloud.name = "gitea"
        cloud.add(1, "open")
        own = FakeForge(host="gitea.example.com", http_user=True)
        own.name = "gitea"
        own.fail["list"] = refused("FORGE_UNAVAILABLE", status=503)
        harness = Harness({"gitea:gitea.com/acme/infra": cloud, GITEA_REPO: own}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual({"gitea": {"ok": 1, "unreachable": 1}}, self.health(harness))

    def test_a_provider_recovers_at_the_next_sweep(self):
        forge = FakeForge()
        forge.fail["list"] = refused("FORGE_UNAVAILABLE", status=503)
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        self.assertFalse(harness.metrics.forge_health[-1][0].connected)
        del forge.fail["list"]
        harness.sweep.run_once()
        self.assertTrue(harness.metrics.forge_health[-1][0].connected)
        self.assertEqual(2, len(harness.metrics.forge_health))

    def test_a_reading_that_is_only_incomplete_leaves_the_provider_connected(self):
        """A cold detail cache and a foreign author are not connection faults."""
        forge = FakeForge()
        for number in range(1, 200):
            forge.add(number, "merged")
        harness = Harness({REPO: forge})  # the default interval's budget leaves proposals unread
        harness.sweep.run_once()
        self.assertIn("warming", harness.metrics.failures)
        self.assertEqual({"fake": {"ok": 1}}, self.health(harness))
        foreign = FakeForge()
        foreign.add(1, "open", author="someone-else")
        harness = Harness({REPO: foreign}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual(["forge"], harness.metrics.failures)
        self.assertEqual({"fake": {"ok": 1}}, self.health(harness))

    def test_a_per_proposal_read_that_fails_leaves_the_connection_as_the_listing_found_it(self):
        """The listing answered with a credential the forge accepted; one proposal's read is not the connection."""
        for failure in (
            refused("FORGE_NOT_FOUND", status=404),
            refused("FORGE_FORBIDDEN"),
            refused("FORGE_UNAVAILABLE", status=503),
            RuntimeError("a parse fault"),
        ):
            with self.subTest(failure=repr(failure)):
                forge = FakeForge()
                forge.add(1, "merged")
                forge.fail["reviews"] = failure
                harness = Harness({REPO: forge}, interval=WIDE)
                harness.sweep.run_once()
                self.assertEqual(["forge"], harness.metrics.failures, "the reading is still withheld")
                self.assertEqual({"fake": {"ok": 1}}, self.health(harness))
                self.assertTrue(harness.metrics.forge_health[-1][0].connected)

    def test_a_rate_limit_in_a_per_proposal_read_is_the_repositorys_state(self):
        forge = FakeForge()
        forge.add(1, "merged")
        forge.fail["reviews"] = rate_limited()
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual({"fake": {"rate_limited": 1}}, self.health(harness))

    def test_a_credential_that_cannot_name_itself_keeps_the_time_it_was_found(self):
        """Such a repository is not attempted again, so its provider's check does not look fresh."""
        forge = FakeForge(login="")
        harness = Harness({REPO: forge}, interval=WIDE)
        with mock.patch.object(vcs_readings.time, "time", return_value=1000.0):
            harness.sweep.run_once()
        self.assertEqual({"fake": {"identity": 1}}, self.health(harness))
        self.assertEqual(1000.0, harness.metrics.forge_health[-1][0].checked_at)
        calls = forge.whoami_calls
        with mock.patch.object(vcs_readings.time, "time", return_value=5000.0):
            harness.sweep.run_once()
        self.assertEqual(calls, forge.whoami_calls, "a nameless key is not attempted again")
        self.assertEqual({"fake": {"identity": 1}}, self.health(harness))
        self.assertEqual(1000.0, harness.metrics.forge_health[-1][0].checked_at)

    def test_a_provider_with_one_attempted_repository_is_checked_now(self):
        nameless = FakeForge(login="")
        good = FakeForge()
        good.add(1, "open")
        harness = Harness({REPO: nameless, OTHER_REPO: good}, interval=WIDE)
        with mock.patch.object(vcs_readings.time, "time", return_value=1000.0):
            harness.sweep.run_once()
        with mock.patch.object(vcs_readings.time, "time", return_value=5000.0):
            harness.sweep.run_once()
        (report,) = harness.metrics.forge_health[-1]
        self.assertEqual((("identity", 1), ("ok", 1)), report.repositories)
        self.assertEqual(5000.0, report.checked_at)

    def test_a_key_no_forge_serves_is_reported_under_the_provider_it_names(self):
        served = FakeForge()
        served.add(1, "open")
        harness = Harness({REPO: served}, interval=WIDE)
        harness.sweep._managed = lambda: frozenset({REPO, "gitlab:gitlab.example.com/acme/infra"})
        harness.sweep.run_once()
        self.assertEqual({"fake": {"ok": 1}, "gitlab": {"other": 1}}, self.health(harness))

    def test_a_key_with_no_provider_is_reported_as_other(self):
        harness = Harness({}, interval=WIDE)
        harness.sweep._managed = lambda: frozenset({"nowhere.example.com/acme/infra", ":odd/acme/infra"})
        harness.sweep.run_once()
        self.assertEqual({"other": {"other": 2}}, self.health(harness))

    def test_no_text_of_a_managed_key_but_its_provider_reaches_the_report(self):
        marker = "exfiltrated-text"
        harness = Harness({}, interval=WIDE)
        harness.sweep._managed = lambda: frozenset({f"gitlab:{marker}.example.com/{marker}/{marker}"})
        harness.sweep.run_once()
        self.assertNotIn(marker, repr(harness.metrics.forge_health[-1]))

    def test_no_managed_repository_reports_no_provider(self):
        harness = Harness({}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual([()], harness.metrics.forge_health)

    def test_an_unreadable_managed_list_keeps_the_last_report(self):
        forge = FakeForge()
        forge.add(1, "open")
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        harness.sweep._managed = mock.Mock(side_effect=OSError("state unreadable"))
        harness.sweep.run_once()
        self.assertEqual(1, len(harness.metrics.forge_health))

    def test_the_worst_state_of_one_attempt_is_the_one_kept(self):
        self.assertEqual("unauthorized", vcs_readings._worse("rate_limited", "unauthorized"))
        self.assertEqual("unreachable", vcs_readings._worse("unreachable", "ok"))
        self.assertEqual(set(vcs_readings.CONNECTION_STATES), {
            "ok", "unauthorized", "not_found", "unreachable", "rate_limited", "identity", "other",
        })


class FakeListing:
    """The shared listing as the sweep reads it: one signal a managed key, None for none."""

    def __init__(self, **signals):
        self.signals: dict[str, object] = dict(signals)
        self.asked: list[tuple[str, float]] = []
        # What the listing's last ended refresh met: (connection state, epoch seconds) a managed key.
        self.connections: dict[str, tuple[str, float]] = {}

    def signal(self, key, max_age):
        self.asked.append((key, max_age))
        return self.signals.get(key)

    def connection(self, key):
        return self.connections.get(key)


def signal(*rows, changes=0):
    """A shared listing's signal: the (number, update time) of each open proposal, and its change count."""
    return proposal_listing.Signal(changes, frozenset(rows))


def held() -> WorkspaceError:
    return forge_budget.held(2_000_000_000)


class SharedListingTest(unittest.TestCase):
    """Step 1 with the shared listing on: which repositories it lists, and when a kept listing counts."""

    def setUp(self):
        self.forge, self.other = FakeForge(), FakeForge()
        self.forge.add(1, "open", updated="t1")
        self.forge.add(2, "merged")
        self.other.add(1, "closed", closer={"actor": "alice", "bot": False})
        self.listing = FakeListing(**{REPO: signal((1, "t1")), OTHER_REPO: signal()})
        self.harness = Harness(
            {REPO: self.forge, OTHER_REPO: self.other}, interval=WIDE, proposal_listing=lambda: self.listing
        )

    def lists(self, forge):
        return forge.calls.count("list")

    def counts(self):
        outcomes = self.harness.last()[0]
        return (outcomes.open, outcomes.merged, outcomes.closed)

    def test_a_proposal_that_came_and_went_between_two_refreshes_is_listed(self):
        self.harness.sweep.run_once()
        # The broker opened a proposal and the forge merged it before the
        # next refresh: the open rows are as they were, the count is not.
        self.listing.signals[REPO] = signal((1, "t1"), changes=2)
        self.forge.add(3, "merged")

        self.harness.sweep.run_once()

        self.assertEqual((self.lists(self.forge), self.lists(self.other)), (2, 1))
        self.assertEqual(self.counts(), (1, 2, 1))
        # Nothing in the rows says that listing showed it, so one more follows, and no third.
        self.harness.sweep.run_once()
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 3, "one more listing a change, not one a sweep")

    def test_a_listing_behind_a_proposal_that_came_and_went_is_not_kept(self):
        # As above, but the sweep's own listing does not show the merged
        # proposal yet: the rows cannot say so, so the next sweep lists again.
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal((1, "t1"), changes=2)
        self.harness.sweep.run_once()
        self.assertEqual(self.counts(), (1, 1, 1))
        self.forge.add(3, "merged")

        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 3, "a listing behind the signal was called current")
        self.assertEqual(self.counts(), (1, 2, 1))

    def test_a_listing_that_still_shows_merged_a_proposal_the_signal_saw_reopen_is_not_kept(self):
        # The shared listing's refresh saw #2 open again; the sweep's own
        # listing comes from an index that still says merged.
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal((1, "t1"), (2, "t2"), changes=1)
        self.harness.sweep.run_once()
        self.assertEqual(self.counts(), (1, 1, 1))
        self.forge.proposals[2].update(state="open", updated="t2")

        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 3, "a listing behind the signal was called current")
        self.assertEqual(self.counts(), (2, 0, 1))
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 3)

    def test_a_signal_that_names_a_proposal_the_sweep_s_listing_lacks_is_not_kept(self):
        # The broker adds a proposal to the shared listing as it opens it;
        # the forge's own listing can show it a moment later.
        self.listing.signals[REPO] = signal((1, "t1"), (3, "t3"), changes=1)
        self.harness.sweep.run_once()
        self.assertEqual(self.counts(), (1, 1, 1))
        self.forge.add(3, "open", updated="t3")

        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 2, "a listing short of the signal's proposal was called current")
        self.assertEqual(self.counts(), (2, 1, 1))
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 2)

    def test_a_listing_that_lacks_the_signal_s_proposal_twice_running_is_still_not_kept(self):
        # A listing that repeats is the forge's steady answer for the other
        # ways to disagree, never for this one: kept, the open count would
        # stay one short until the next change.
        self.listing.signals[REPO] = signal((1, "t1"), (3, "t3"), changes=1)
        self.harness.sweep.run_once()
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 2)
        self.forge.add(3, "open", updated="t3")

        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 3, "a listing twice short of the signal's proposal was called current")
        self.assertEqual(self.counts(), (2, 1, 1))

    def test_a_rate_limit_in_a_per_proposal_read_is_the_state_of_a_repository_not_listed_that_sweep(self):
        self.harness.sweep.run_once()
        # Step 2 reads the proposal again over the kept listing; step 1 does not list.
        del self.harness.sweep._cache[("github.com", "acme/infra", 1)]
        self.forge.fail["view"] = rate_limited()

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 1)
        (report,) = self.harness.metrics.forge_health[-1]
        self.assertEqual(dict(report.repositories), {"ok": 1, "rate_limited": 1})

    def test_with_no_shared_listing_every_repository_is_listed_every_sweep(self):
        for listing in (None, lambda: None):
            with self.subTest(off=listing is None):
                forge = FakeForge()
                forge.add(1, "open")
                harness = Harness({REPO: forge, OTHER_REPO: forge}, interval=WIDE, proposal_listing=listing)
                harness.sweep.run_once()
                harness.sweep.run_once()
                self.assertEqual(forge.calls.count("list"), 4)
                self.assertEqual(len(harness.metrics.readings), 2)

    def test_an_unchanged_shared_listing_lists_no_repository_again_and_the_readings_are_taken(self):
        with mock.patch.object(vcs_readings.time, "time", return_value=1000.0):
            self.harness.sweep.run_once()
        self.assertEqual((self.lists(self.forge), self.lists(self.other)), (1, 1))
        calls = len(self.forge.calls) + len(self.other.calls)
        self.harness.clock.now += 240

        with mock.patch.object(vcs_readings.time, "time", return_value=1240.0):
            self.harness.sweep.run_once()

        self.assertEqual(len(self.forge.calls) + len(self.other.calls), calls, "an unchanged repository cost a forge call")
        self.assertEqual(len(self.harness.metrics.readings), 2)
        outcomes, details = self.harness.last()
        self.assertEqual(self.counts(), (1, 1, 1))
        self.assertEqual(details.closed_by, {"install": 0, "human": 1, "bot": 0})
        self.assertEqual((outcomes.taken_at, details.taken_at), (1240.0, 1240.0))
        self.assertEqual(self.harness.metrics.failures, [])

    def test_a_changed_shared_listing_lists_that_repository_alone(self):
        changes = {
            "a proposal appeared": signal((1, "t1"), (3, "t1")),
            "a proposal left": signal(),
            "a newer update time": signal((1, "t2")),
        }
        for what, changed in changes.items():
            with self.subTest(what):
                self.setUp()
                self.harness.sweep.run_once()
                self.forge.proposals[1]["state"] = "merged"
                self.other.add(2, "open")
                self.listing.signals[REPO] = changed

                self.harness.sweep.run_once()

                self.assertEqual((self.lists(self.forge), self.lists(self.other)), (2, 1))
                # The listed repository's new state, and the other's kept one.
                self.assertEqual(self.counts(), (0, 2, 1))

    def test_a_listed_repository_is_not_listed_again_for_the_same_change(self):
        self.harness.sweep.run_once()
        self.forge.proposals[1]["updated"] = "t2"
        self.listing.signals[REPO] = signal((1, "t2"))
        self.harness.sweep.run_once()
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 2)

    def test_a_listing_that_still_shows_a_proposal_the_signal_saw_leave_is_not_kept(self):
        # The shared listing's refresh saw the merge; the sweep's own listing
        # comes from an index that has not caught up and still says open.
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal(changes=1)
        self.harness.sweep.run_once()
        self.assertEqual(self.counts(), (1, 1, 1))
        self.forge.proposals[1].update(state="merged", updated="t2")

        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 3, "a listing behind the signal was called current")
        self.assertEqual(self.counts(), (0, 2, 1))
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 3)

    def test_a_listing_that_shows_an_open_proposal_at_an_older_update_time_is_not_kept(self):
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal((1, "t2"))
        self.harness.sweep.run_once()
        self.forge.proposals[1]["updated"] = "t2"

        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 3, "a listing behind the signal was called current")
        self.assertEqual(self.harness.sweep._kept[REPO].proposals[0]["updated"], "t2")
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 3)

    def test_a_listing_that_never_agrees_with_the_signal_is_listed_once_more_and_then_kept(self):
        # A forge whose two listings date a proposal differently: the second
        # listing repeats the first beside the same signal, so it is kept.
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal((1, "another clock"))
        for _ in range(4):
            self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 3)
        self.assertEqual(self.counts(), (1, 1, 1))

        self.listing.signals[REPO] = signal((1, "another clock"), changes=1)
        for _ in range(4):
            self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 5, "one more listing a change, not one a sweep")

    def test_a_repository_not_listed_since_the_start_is_listed_whatever_the_shared_listing_says(self):
        self.harness.sweep.run_once()
        added = FakeForge()
        added.add(1, "open")
        self.harness.forges[GITEA_REPO] = added
        added.name = "gitea"

        self.harness.sweep.run_once()

        self.assertEqual((self.lists(self.forge), self.lists(self.other), self.lists(added)), (1, 1, 1))

    def test_a_listing_more_than_a_day_old_is_read_again(self):
        self.harness.sweep.run_once()
        self.harness.clock.now += vcs_readings.VCS_READINGS_BACKSTOP_SECONDS
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 1, "a listing exactly a day old was read again")

        self.forge.proposals[2]["state"] = "closed"
        self.harness.clock.now += 1
        self.harness.sweep.run_once()

        self.assertEqual((self.lists(self.forge), self.lists(self.other)), (2, 2))
        self.assertEqual(self.counts(), (1, 0, 2))
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 2, "the backstop counts from the last listing")

    def test_a_repository_the_shared_listing_gives_no_signal_for_is_listed_every_sweep(self):
        # A repository with more open pull requests than a refresh reads, or one
        # whose refresh keeps failing, never has a signal: the sweep asks itself.
        self.harness.sweep.run_once()
        self.listing.signals[OTHER_REPO] = None
        self.other.add(2, "merged")

        for sweep in (2, 3):
            self.harness.sweep.run_once()
            self.assertEqual(self.lists(self.other), sweep)
            self.assertEqual(len(self.harness.metrics.readings), sweep, "its readings were withheld")

        self.assertEqual(self.lists(self.forge), 1, "a repository with a signal was listed again")
        self.assertEqual(self.counts(), (1, 2, 1))
        self.assertEqual(self.harness.metrics.failures, [])
        (report,) = self.harness.metrics.forge_health[-1]
        self.assertEqual(report.repositories, (("ok", 2),))

    def test_a_repository_with_no_signal_whose_listing_is_held_withholds_its_readings(self):
        self.harness.sweep.run_once()
        self.listing.signals[OTHER_REPO] = None
        self.other.fail["list"] = held()

        with self.assertLogs(LOGGER_NAME, level="INFO"):
            self.harness.sweep.run_once()

        self.assertEqual(len(self.harness.metrics.readings), 1, "nothing confirms the kept listing")
        self.assertEqual(self.harness.metrics.failures, ["held"])

    def test_a_listing_due_by_its_age_alone_that_is_held_gives_the_kept_listing(self):
        self.harness.sweep.run_once()
        self.harness.clock.now += vcs_readings.VCS_READINGS_BACKSTOP_SECONDS + 1
        # The sweep reaches OTHER_REPO first; REPO is on the same quota and due the same way.
        self.other.fail["list"] = held()
        calls = len(self.forge.calls)

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            self.harness.sweep.run_once()

        self.assertIn("held", logs.output[0])
        self.assertEqual(len(self.harness.metrics.readings), 2, "a hold withheld a listing the shared listing confirms")
        self.assertEqual(self.counts(), (1, 1, 1))
        self.assertEqual(self.harness.metrics.failures, [])
        self.assertEqual(len(self.forge.calls), calls, "a repository on the held quota was asked")
        self.assertEqual(self.repositories(), (("ok", 2),))

        self.other.fail.clear()
        self.forge.proposals[1]["state"] = "merged"
        lists = (self.lists(self.forge), self.lists(self.other))
        self.harness.sweep.run_once()
        self.assertEqual(
            (self.lists(self.forge), self.lists(self.other)),
            (lists[0] + 1, lists[1] + 1),
            "a hold counted as a listing: both are still due",
        )
        self.assertEqual(self.counts(), (0, 2, 1))

    def test_a_changed_listing_that_is_held_is_not_served_from_the_kept_one(self):
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal((1, "t2"))
        self.forge.fail["list"] = held()

        with self.assertLogs(LOGGER_NAME, level="INFO"):
            self.harness.sweep.run_once()

        self.assertEqual(len(self.harness.metrics.readings), 1, "the kept listing of a changed repository was published")
        self.assertEqual(self.harness.metrics.failures, ["held"])

    def repositories(self):
        (report,) = self.harness.metrics.forge_health[-1]
        return report.repositories

    def test_a_refresh_the_forge_refused_is_the_connection_of_a_repository_the_sweep_could_not_ask(self):
        self.harness.sweep.run_once()
        self.assertEqual(self.repositories(), (("ok", 2),))
        # The shared listing's refresh met a credential the forge no longer takes: no rows, so no
        # signal, and the sweep's own listing of it is held.
        self.listing.signals[REPO] = None
        self.listing.connections[REPO] = ("unauthorized", time.time() + 1)
        self.forge.fail["list"] = held()

        with self.assertLogs(LOGGER_NAME, level="INFO"):
            self.harness.sweep.run_once()

        self.assertEqual(self.repositories(), (("unauthorized", 1), ("ok", 1)))
        self.assertFalse(self.harness.metrics.forge_health[-1][0].connected)

    def test_a_refused_refresh_has_the_sweep_ask_the_forge_itself_and_its_answer_is_the_state(self):
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = None
        self.listing.connections[REPO] = ("unauthorized", time.time() - 1)
        self.forge.fail["list"] = refused("FORGE_NOT_FOUND", 404)

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 2)
        self.assertEqual(self.repositories(), (("not_found", 1), ("ok", 1)))

    def test_a_later_refresh_that_worked_clears_a_state_the_sweep_s_own_attempt_left(self):
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal((1, "t2"))
        self.forge.fail["list"] = refused("FORGE_NOT_FOUND", 404)
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            self.harness.sweep.run_once()
        self.assertEqual(self.repositories(), (("not_found", 1), ("ok", 1)))
        self.forge.fail.clear()
        calls = len(self.forge.calls)

        # The signal is back where the kept listing has it, so the sweep does not list.
        self.listing.signals[REPO] = signal((1, "t1"))
        self.listing.connections[REPO] = ("ok", time.time() + 2)
        self.harness.sweep.run_once()

        self.assertEqual(len(self.forge.calls), calls)
        self.assertEqual(self.repositories(), (("ok", 2),))

    def test_a_refresh_older_than_the_sweep_s_own_listing_changes_nothing(self):
        self.listing.connections[REPO] = ("unauthorized", time.time() - 3600)
        self.harness.sweep.run_once()
        self.harness.sweep.run_once()
        self.assertEqual(self.repositories(), (("ok", 2),))

    def test_a_refresh_that_was_held_or_rate_limited_says_nothing_and_changes_nothing(self):
        # `ProposalListing.connection` keeps its last answer through both, and has none before a refresh ends.
        self.harness.sweep.run_once()
        calls = len(self.forge.calls)
        self.harness.sweep.run_once()
        self.assertEqual(self.repositories(), (("ok", 2),))
        self.assertEqual(len(self.forge.calls), calls)

    def test_a_refresh_that_ended_during_the_sweep_before_its_own_listing_is_the_older_of_the_two(self):
        started = time.time()
        wall = [started]

        def refresh_ends(page):
            # After the sweep began, and before the sweep's own listing of the repository answers.
            self.listing.connections[REPO] = ("unreachable", started + 5)
            wall[0] = started + 30

        self.forge.before_page = refresh_ends
        with mock.patch.object(vcs_readings.time, "time", side_effect=lambda: wall[0]):
            self.harness.sweep.run_once()
            self.forge.before_page = None
            self.assertEqual(self.repositories(), (("ok", 2),))
            wall[0] = started + 270

            self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 1)
        self.assertEqual(self.repositories(), (("ok", 2),), "a refresh older than the sweep's own listing replaced it")

    def test_the_sweep_s_own_listing_this_sweep_is_the_state_whatever_the_shared_listing_met(self):
        self.listing.connections[REPO] = ("unauthorized", time.time() + 3600)
        self.harness.sweep.run_once()
        self.assertEqual(self.repositories(), (("ok", 2),), "the sweep listed it this sweep and the forge answered")

    def test_with_the_shared_listing_off_its_refreshes_are_not_read(self):
        self.listing.connections[REPO] = ("unauthorized", time.time() + 3600)
        harness = Harness({REPO: self.forge, OTHER_REPO: self.other}, interval=WIDE, proposal_listing=lambda: None)
        harness.sweep.run_once()
        # A held listing call leaves the repository not checked, which is when the sweep turns to a refresh.
        self.forge.fail["list"] = held()
        harness.sweep.run_once()
        (report,) = harness.metrics.forge_health[-1]
        self.assertEqual(report.repositories, (("ok", 2),))

    def test_the_signal_coming_back_is_listed_once_more_and_then_not_again(self):
        self.harness.sweep.run_once()
        kept = self.listing.signals[OTHER_REPO]
        self.listing.signals[OTHER_REPO] = None
        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.other), 2)
        self.listing.signals[OTHER_REPO] = kept

        self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.other), 3, "the listing read with no signal carries none to compare")
        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.other), 3)
        self.assertEqual(len(self.harness.metrics.readings), 4)
        self.assertEqual(self.harness.metrics.failures, [])

    def test_a_first_listing_with_no_signal_is_a_reading_and_is_read_again_when_the_signal_comes(self):
        self.listing.signals[OTHER_REPO] = None
        self.harness.sweep.run_once()
        self.assertEqual(len(self.harness.metrics.readings), 1, "step 1's own listing is current the sweep it is read")

        self.listing.signals[OTHER_REPO] = signal()
        self.harness.sweep.run_once()
        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.other), 2)
        self.assertEqual(len(self.harness.metrics.readings), 3)

    def test_a_listing_that_fails_is_tried_again_the_next_sweep(self):
        self.harness.sweep.run_once()
        self.listing.signals[REPO] = signal((1, "t2"))
        self.forge.fail["list"] = WorkspaceError("down", status=503, code="FORGE_UNAVAILABLE")
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            self.harness.sweep.run_once()
        self.assertEqual(len(self.harness.metrics.readings), 1, "the kept listing of a changed repository was published")
        self.forge.fail.clear()
        self.forge.proposals[1]["state"] = "closed"

        self.harness.sweep.run_once()

        self.assertEqual(self.lists(self.forge), 3)
        self.assertEqual(self.counts(), (0, 1, 2))

    def test_a_failed_tally_is_tallied_again_the_next_sweep(self):
        forge = FakeForge()
        for number in range(1, 1102):
            forge.add(number, "merged")
        listing = FakeListing(**{REPO: signal()})
        harness = Harness({REPO: forge}, interval=WIDE, proposal_listing=lambda: listing)
        forge.fail["tally"] = WorkspaceError("down", status=503, code="FORGE_UNAVAILABLE")
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()
        forge.fail.clear()

        harness.sweep.run_once()

        self.assertEqual(forge.calls.count("tally"), 2)
        self.assertEqual(harness.last()[0].merged, 1101)
        harness.sweep.run_once()
        self.assertEqual(forge.calls.count("tally"), 2, "a kept tally was asked again")
        self.assertEqual(harness.last()[0].merged, 1101)
        self.assertEqual(harness.metrics.failures[-1], "truncated")

    def test_step_two_goes_on_over_the_kept_listing_without_listing_again(self):
        forge = FakeForge()
        for number in range(1, 41):
            forge.add(number, "merged")
        listing = FakeListing(**{REPO: signal()})
        harness = Harness({REPO: forge}, proposal_listing=lambda: listing)
        harness.sweep.run_once()
        self.assertIsNone(harness.last()[1])
        read = forge.detail_calls()
        for _ in range(8):
            harness.clock.now += vcs_readings.VCS_READINGS_TTL_SECONDS
            harness.sweep.run_once()
        self.assertGreater(forge.detail_calls(), read)
        self.assertEqual(forge.calls.count("list"), 1)
        self.assertEqual(sum(harness.last()[1].buckets["merged"].values()) > 0, True)
        self.assertEqual(harness.last()[1].buckets["merged"][math.inf], 40)

    def test_the_signal_is_asked_for_within_the_age_a_reading_is_kept(self):
        self.harness.sweep.run_once()
        self.assertEqual(
            sorted(self.listing.asked),
            sorted((key, vcs_readings.VCS_READINGS_STALE_SECONDS) for key in (REPO, OTHER_REPO)),
        )

    def test_a_listing_the_broker_starts_after_the_sweep_is_read_from_the_next_sweep(self):
        started: list = []
        harness = Harness(
            {REPO: self.forge}, interval=WIDE, proposal_listing=lambda: started[0] if started else None
        )
        harness.sweep.run_once()
        harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 2)
        started.append(self.listing)
        harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 3, "the kept listing carries no signal of that listing's yet")
        harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 3)

    def test_a_shared_listing_that_is_gone_lists_every_repository_again(self):
        present = [self.listing]
        harness = Harness({REPO: self.forge}, interval=WIDE, proposal_listing=lambda: present[0])
        harness.sweep.run_once()
        harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 1)
        present[0] = None
        harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 2)

    def test_a_repository_not_listed_keeps_the_state_and_time_of_its_last_listing(self):
        self.forge.fail["list"] = WorkspaceError("no", status=403, code="FORGE_FORBIDDEN")
        with self.assertLogs(LOGGER_NAME, level="WARNING"), mock.patch.object(vcs_readings.time, "time", return_value=5000.0):
            self.harness.sweep.run_once()
        self.forge.fail.clear()
        with mock.patch.object(vcs_readings.time, "time", return_value=6000.0):
            self.harness.sweep.run_once()
        self.assertEqual(self.lists(self.forge), 2, "a repository whose listing failed was not listed again")
        with mock.patch.object(vcs_readings.time, "time", return_value=7000.0):
            self.harness.sweep.run_once()

        (report,) = self.harness.metrics.forge_health[-1]
        self.assertEqual(report.repositories, (("ok", 2),))
        self.assertEqual(report.checked_at, 6000.0)

    def test_a_repository_that_leaves_the_list_and_returns_is_listed_again(self):
        self.harness.sweep.run_once()
        other = self.harness.forges.pop(OTHER_REPO)
        self.harness.sweep.run_once()
        self.harness.forges[OTHER_REPO] = other

        self.harness.sweep.run_once()

        self.assertEqual((self.lists(self.forge), self.lists(other)), (1, 2))


class JobRecorder:
    """A forge-call budget as far as the sweep uses one: the job its calls are named."""

    def __init__(self):
        self.job = ""

    def named(self, job):
        recorder = self

        class Named:
            def __enter__(self):
                self.before, recorder.job = recorder.job, job

            def __exit__(self, *exc):
                recorder.job = self.before

        return Named()


class BrokerHoldTest(unittest.TestCase):
    """A call the forge-call budget held is not the forge's refusal."""

    def health(self, harness):
        return {f.provider: dict(f.repositories) for f in harness.metrics.forge_health[-1]}

    def recorded(self, forge, listing=None):
        """A harness over `forge` whose every forge call is recorded with the job it was named."""
        budget = JobRecorder()
        harness = Harness(
            {REPO: forge}, interval=WIDE, budget=budget, proposal_listing=(lambda: listing) if listing else None
        )
        jobs: list[tuple[str, str]] = []
        harness.sweep._transport_for = lambda forge, repo: _RecordingTransport(forge, budget, jobs)
        return harness, budget, jobs

    def named_pair(self, first, second, **kwargs):
        """Two repositories on one quota the sweep has read whole, so its calls for them name its job."""
        listing = FakeListing(**{OTHER_REPO: signal(), REPO: signal()})
        harness = Harness({OTHER_REPO: first, REPO: second}, interval=WIDE, proposal_listing=lambda: listing, **kwargs)
        harness.sweep.run_once()
        self.assertTrue(harness.sweep._names_job(OTHER_REPO, listing) and harness.sweep._names_job(REPO, listing))
        del harness.metrics.failures[:]
        return harness, listing

    def test_with_the_shared_listing_off_no_call_of_the_sweep_names_a_job(self):
        forge = FakeForge(http_user=True)
        forge.add(1, "closed")
        harness, budget, jobs = self.recorded(forge)

        harness.sweep.run_once()
        forge.add(2, "closed")
        harness.sweep.run_once()

        self.assertEqual({path for path, _ in jobs}, {"user", "list", "reviews", "view", "commits", "closer"})
        self.assertEqual({job for _, job in jobs}, {forge_budget.JOB_NONE})

    def test_a_repository_s_first_pass_names_no_job_and_its_later_calls_are_the_readings_job(self):
        forge = FakeForge(http_user=True)
        forge.add(1, "closed")
        listing = FakeListing(**{REPO: signal()})
        harness, budget, jobs = self.recorded(forge, listing)

        harness.sweep.run_once()

        self.assertEqual({path for path, _ in jobs}, {"user", "list", "reviews", "view", "commits", "closer"})
        self.assertEqual({job for _, job in jobs}, {forge_budget.JOB_NONE}, "the first pass after a start named a job")
        del jobs[:]
        forge.add(2, "closed")
        listing.signals[REPO] = signal(changes=1)

        harness.sweep.run_once()

        # Step 1's listing is the priority-2 job; step 2's reads stay priority 4.
        self.assertEqual({path for path, job in jobs if job == forge_budget.JOB_READINGS_LISTING}, {"list"})
        self.assertEqual(
            {path for path, job in jobs if job == forge_budget.JOB_READINGS_SWEEP},
            {"reviews", "view", "commits", "closer"},
        )
        self.assertEqual(len(jobs), sum(job != forge_budget.JOB_NONE for _, job in jobs), "a later call named no job")
        self.assertEqual(forge_budget.job_priority(forge_budget.JOB_READINGS_LISTING), forge_budget.PRIORITY_INTAKE)
        self.assertEqual(forge_budget.job_priority(forge_budget.JOB_READINGS_SWEEP), forge_budget.PRIORITY_NUMBERS)
        self.assertEqual(budget.job, "", "the job name outlived the sweep")

    def test_a_listing_taken_with_no_signal_is_still_the_first_pass(self):
        forge = FakeForge(http_user=True)
        forge.add(1, "closed")
        listing = FakeListing()
        harness, budget, jobs = self.recorded(forge, listing)
        harness.sweep.run_once()
        del jobs[:]
        listing.signals[REPO] = signal()

        harness.sweep.run_once()

        self.assertEqual([job for path, job in jobs if path == "list"], [forge_budget.JOB_NONE])
        del jobs[:]
        listing.signals[REPO] = signal(changes=1)
        harness.sweep.run_once()
        # Past the first pass a listing is step 1's own job, priority 2.
        self.assertEqual([job for path, job in jobs if path == "list"], [forge_budget.JOB_READINGS_LISTING])

    def test_a_repository_step_two_has_not_read_whole_is_still_the_first_pass(self):
        forge = FakeForge(http_user=True)
        for number in range(1, 4):
            forge.add(number, "closed")
        listing = FakeListing(**{REPO: signal()})
        harness, budget, jobs = self.recorded(forge, listing)
        harness.sweep._budget = harness.sweep._capacity = 1  # one proposal's worth: the rest are still warming
        harness.sweep.run_once()
        self.assertIsNone(harness.last()[1], "step 2 read every proposal on a budget of one call")
        del jobs[:]
        harness.sweep._budget = harness.sweep._capacity = 1000

        harness.sweep.run_once()

        self.assertTrue(jobs)
        self.assertEqual({job for _, job in jobs}, {forge_budget.JOB_NONE})
        self.assertIsNotNone(harness.last()[1])

    def test_a_hold_on_a_quota_does_not_stop_a_repository_still_on_its_first_pass(self):
        first, second = FakeForge(), FakeForge()
        for forge in (first, second):
            forge.add(1, "open")
        listing = FakeListing(**{OTHER_REPO: signal()})
        harness = Harness({OTHER_REPO: first}, interval=WIDE, proposal_listing=lambda: listing)
        harness.sweep.run_once()
        harness.forges[REPO] = second  # managed since the last sweep: its first pass
        listing.signals[OTHER_REPO] = signal(changes=1)
        first.fail["list"] = held()

        harness.sweep.run_once()

        self.assertEqual(second.calls.count("list"), 1, "a hold of the named job kept an unnamed listing from the forge")

    def test_a_held_listing_is_not_a_rate_limited_connection(self):
        forge = FakeForge()
        forge.add(1, "open")
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        forge.fail["list"] = held()

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"), self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            harness.sweep.run_once()

        self.assertEqual(self.health(harness), {"fake": {"ok": 1}})
        self.assertEqual(harness.metrics.failures, ["held"])
        self.assertEqual(len(harness.metrics.readings), 1, "a held listing published a reading")
        self.assertIn("held", logs.output[0])

    def test_the_forge_s_own_refusal_is_still_a_rate_limited_connection(self):
        forge = FakeForge()
        forge.add(1, "open")
        harness = Harness({REPO: forge}, interval=WIDE)
        forge.fail["list"] = rate_limited()
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()
        self.assertEqual(self.health(harness), {"fake": {"rate_limited": 1}})
        self.assertEqual(harness.metrics.failures, ["rate_limited"])

    def test_a_repository_held_before_it_was_ever_listed_is_in_no_connection_state(self):
        forge, other = FakeForge(), FakeForge(host="gitea.example.com")
        other.name = "gitea"
        other.add(1, "open")
        forge.fail["list"] = held()
        harness = Harness({REPO: forge, GITEA_REPO: other}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual(self.health(harness), {"gitea": {"ok": 1}})
        self.assertEqual(harness.metrics.readings, [])

    def test_a_hold_ends_the_sweeps_calls_on_that_quota_and_no_other(self):
        first, second, elsewhere = FakeForge(), FakeForge(), FakeForge(host="gitea.example.com")
        elsewhere.name = "gitea"
        for forge in (first, second, elsewhere):
            forge.add(1, "open", updated="t1")
        listing = FakeListing(**dict.fromkeys((OTHER_REPO, REPO, GITEA_REPO), signal((1, "t1"))))
        harness = Harness(
            {OTHER_REPO: first, REPO: second, GITEA_REPO: elsewhere}, interval=WIDE, proposal_listing=lambda: listing
        )
        harness.sweep.run_once()
        calls = len(second.calls)
        for key in (OTHER_REPO, REPO, GITEA_REPO):
            listing.signals[key] = signal((1, "t1"), changes=1)
        first.fail["list"] = held()

        harness.sweep.run_once()

        self.assertEqual(first.calls.count("list"), 2)
        self.assertEqual(len(second.calls), calls, "a repository on the held quota was asked")
        self.assertEqual(elsewhere.calls.count("list"), 2)
        self.assertEqual(sorted(harness.metrics.failures), ["held", "held"])

    def test_a_held_per_proposal_read_does_not_stop_a_later_repository_s_listing(self):
        # Step 2 is `readings-sweep`, priority 4; step 1 is `readings-listing`,
        # priority 2 and, on GitHub, another quota: the budget that holds the
        # first may admit the second.
        first, second = FakeForge(), FakeForge()
        for forge in (first, second):
            forge.add(1, "open", updated="t1")
        listing = FakeListing(**dict.fromkeys((OTHER_REPO, REPO), signal((1, "t1"))))
        harness = Harness({OTHER_REPO: first, REPO: second}, interval=WIDE, proposal_listing=lambda: listing)
        harness.sweep.run_once()
        for forge in (first, second):
            forge.proposals[1].update(state="merged", updated="t2")
            listing.signals[OTHER_REPO] = listing.signals[REPO] = signal(changes=1)
        first.fail["reviews"] = held()
        calls = len(second.calls)

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            harness.sweep.run_once()

        self.assertEqual(second.calls[calls:], ["list"], "the later repository's listing was not asked, or its reads were")
        outcomes, details = harness.last()
        self.assertEqual((outcomes.open, outcomes.merged), (0, 2))
        self.assertIsNone(details)
        self.assertEqual(sorted(harness.metrics.failures), ["held", "held"])
        self.assertEqual(sum("held the sweep's per-proposal calls" in line for line in logs.output), 1)

    def cut_read(self, verb):
        """A named repository whose one proposal changed and whose per-proposal read the budget holds at `verb`."""
        forge = FakeForge()
        forge.add(1, "open", updated="t1")
        listing = FakeListing(**{REPO: signal((1, "t1"))})
        harness, _, jobs = self.recorded(forge, listing)
        harness.sweep.run_once()
        forge.proposals[1]["updated"] = "t2"
        listing.signals[REPO] = signal((1, "t2"), changes=1)
        forge.fail[verb] = held()
        del jobs[:]
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        del forge.fail[verb]
        return harness, forge, listing, jobs

    def test_a_per_proposal_read_a_hold_cut_part_way_is_read_unnamed_the_next_sweep(self):
        # Priority 4 may earn fewer calls a sweep than one proposal's read
        # takes: named again, the read would be cut at the same call for good.
        harness, forge, listing, jobs = self.cut_read("view")
        self.assertEqual(
            jobs,
            [
                ("list", forge_budget.JOB_READINGS_LISTING),
                ("reviews", forge_budget.JOB_READINGS_SWEEP),
                ("view", forge_budget.JOB_READINGS_SWEEP),
            ],
        )
        self.assertIsNone(harness.last()[1])
        del jobs[:]

        harness.sweep.run_once()

        self.assertEqual(jobs, [(verb, forge_budget.JOB_NONE) for verb in ("reviews", "view", "commits")])
        self.assertIsNotNone(harness.last()[1])
        # Only that one read: the next changed proposal names the job again.
        forge.proposals[1]["updated"] = "t3"
        listing.signals[REPO] = signal((1, "t3"), changes=2)
        del jobs[:]
        harness.sweep.run_once()
        self.assertEqual({job for verb, job in jobs if verb != "list"}, {forge_budget.JOB_READINGS_SWEEP})

    def test_a_per_proposal_read_held_at_its_first_call_stays_named(self):
        harness, _, _, jobs = self.cut_read("reviews")
        del jobs[:]

        harness.sweep.run_once()

        self.assertEqual(jobs, [(verb, forge_budget.JOB_READINGS_SWEEP) for verb in ("reviews", "view", "commits")])

    def test_only_one_proposal_a_sweep_is_read_unnamed_after_a_cut(self):
        harness, forge, listing, jobs = self.cut_read("view")
        forge.add(2, "open", updated="t1")
        listing.signals[REPO] = signal((1, "t2"), (2, "t1"), changes=2)
        del jobs[:]

        harness.sweep.run_once()

        reads = [job for verb, job in jobs if verb != "list"]
        self.assertEqual(reads.count(forge_budget.JOB_NONE), 3)
        self.assertEqual(reads.count(forge_budget.JOB_READINGS_SWEEP), 3)

    def test_each_quota_s_cut_read_is_read_unnamed_the_next_sweep(self):
        # A hold ends one quota's per-proposal reads, so two quotas can each
        # have a read cut in one sweep: one place for both would be overwritten
        # by the first quota's next cut before the second quota's was reached.
        hosts = ("a.example.com", "b.example.com")
        keys = [f"fake:{host}/acme/infra" for host in hosts]
        forges = {key: FakeForge(host=host) for key, host in zip(keys, hosts)}
        for forge in forges.values():
            forge.add(1, "open", updated="t1")
        listing = FakeListing(**dict.fromkeys(keys, signal((1, "t1"))))
        budget = JobRecorder()
        harness = Harness(forges, interval=WIDE, budget=budget, proposal_listing=lambda: listing)
        jobs: dict[str, list[tuple[str, str]]] = {host: [] for host in hosts}
        harness.sweep._transport_for = lambda forge, repo: _RecordingTransport(forge, budget, jobs[forge.hosts[0]])
        harness.sweep.run_once()
        for key, forge in forges.items():
            forge.proposals[1]["updated"] = "t2"
            listing.signals[key] = signal((1, "t2"), changes=1)
            forge.fail["view"] = held()
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        for forge in forges.values():
            del forge.fail["view"]
        for recorded in jobs.values():
            del recorded[:]

        harness.sweep.run_once()

        for host in hosts:
            self.assertEqual(
                jobs[host], [(verb, forge_budget.JOB_NONE) for verb in ("reviews", "view", "commits")], host
            )
        self.assertIsNotNone(harness.last()[1])
        self.assertEqual(harness.sweep._cut, {})

    def test_a_cut_read_of_a_repository_that_left_the_list_is_forgotten(self):
        harness, _, _, _ = self.cut_read("view")
        self.assertEqual(len(harness.sweep._cut), 1)

        harness.sweep._evict_unmanaged([])

        self.assertEqual(harness.sweep._cut, {})

    def test_a_later_cut_on_the_quota_does_not_take_the_place_of_one_not_read_yet(self):
        # The proposal cut first is read first, unnamed: a later cut of
        # another, listed before it, would end the repository's reads for the
        # sweep before the first was reached, and take its place for good.
        forge = FakeForge()
        forge.add(1, "open", updated="t1")
        forge.add(2, "open", updated="t1")
        listing = FakeListing(**{REPO: signal((1, "t1"), (2, "t1"))})
        harness, _, jobs = self.recorded(forge, listing)
        harness.sweep.run_once()
        forge.proposals[2]["updated"] = "t2"
        listing.signals[REPO] = signal((1, "t1"), (2, "t2"), changes=1)
        forge.fail["view"] = held()
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        forge.proposals[1]["updated"] = "t2"
        listing.signals[REPO] = signal((1, "t2"), (2, "t2"), changes=2)
        forge.fail["view"] = lambda number: held() if number == 1 else None
        del jobs[:]

        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()

        reads = [job for verb, job in jobs if verb != "list"]
        self.assertEqual(reads[:3], [forge_budget.JOB_NONE] * 3, "the proposal cut first was not read first, unnamed")
        self.assertEqual(reads[3:], [forge_budget.JOB_READINGS_SWEEP] * 2)
        self.assertEqual([[key[2] for key in cut] for cut in harness.sweep._cut.values()], [[1]])
        del forge.fail["view"]
        del jobs[:]

        harness.sweep.run_once()

        self.assertEqual(jobs, [(verb, forge_budget.JOB_NONE) for verb in ("reviews", "view", "commits")])
        self.assertIsNotNone(harness.last()[1])
        self.assertEqual(harness.sweep._cut, {})

    def recorded_pair(self, first, second):
        """A harness over two repositories on one quota, each forge's calls recorded with the job they were named."""
        budget = JobRecorder()
        listing = FakeListing(**{OTHER_REPO: signal((1, "t1")), REPO: signal((1, "t1"))})
        harness = Harness({OTHER_REPO: first, REPO: second}, interval=WIDE, budget=budget, proposal_listing=lambda: listing)
        jobs: dict[int, list[tuple[str, str]]] = {id(first): [], id(second): []}
        harness.sweep._transport_for = lambda forge, repo: _RecordingTransport(forge, budget, jobs[id(forge)])
        return harness, listing, jobs[id(first)], jobs[id(second)]

    def test_a_later_cut_in_another_repository_waits_behind_the_one_cut_first(self):
        # Two are kept for a quota: the one cut first, which is read first,
        # and the latest. Kept alone, the later cut would take the first's
        # place and the first would be read named again, and cut again.
        first, second = FakeForge(), FakeForge()
        for forge in (first, second):
            forge.add(1, "open", updated="t1")
        harness, listing, first_jobs, second_jobs = self.recorded_pair(first, second)
        harness.sweep.run_once()
        first.proposals[1]["updated"] = "t2"
        listing.signals[OTHER_REPO] = signal((1, "t2"), changes=1)
        first.fail["view"] = held()
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        # The next sweep cannot list the first repository, so its cut read is
        # not reached; a read of the second's proposal is cut meanwhile.
        listing.signals[OTHER_REPO] = signal((1, "t2"), changes=2)
        first.fail = {"list": held()}
        del harness.sweep._cache[("github.com", "acme/infra", 1)]
        second.fail["view"] = held()
        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()
        self.assertEqual(
            list(harness.sweep._cut.values()), [(("github.com", "acme/apps", 1), ("github.com", "acme/infra", 1))]
        )
        first.fail.clear()
        second.fail.clear()
        del first_jobs[:], second_jobs[:]

        harness.sweep.run_once()

        self.assertEqual(
            [job for verb, job in first_jobs if verb != "list"],
            [forge_budget.JOB_NONE] * 3,
            "the proposal cut first lost its unnamed read to a later cut",
        )
        self.assertEqual({job for _, job in second_jobs}, {forge_budget.JOB_READINGS_SWEEP})
        self.assertIsNotNone(harness.last()[1])
        self.assertEqual(harness.sweep._cut, {})

    def test_a_held_per_proposal_read_does_not_stop_the_reads_of_a_repository_still_on_its_first_pass(self):
        first, second = FakeForge(), FakeForge()
        for forge in (first, second):
            forge.add(1, "open", updated="t1")
        listing = FakeListing(**{OTHER_REPO: signal((1, "t1"))})
        harness = Harness({OTHER_REPO: first}, interval=WIDE, proposal_listing=lambda: listing)
        harness.sweep.run_once()
        harness.forges[REPO] = second  # managed since the last sweep: its first pass
        first.proposals[1]["updated"] = "t2"
        listing.signals[OTHER_REPO] = signal((1, "t2"), changes=1)
        first.fail["reviews"] = held()

        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()

        self.assertEqual(harness.metrics.failures, ["held"])
        self.assertEqual(
            second.detail_calls(), 3, "a hold of the named job kept an unnamed per-proposal read from the forge"
        )

    def test_a_repository_that_left_the_list_and_returned_names_no_job_until_step_two_has_read_it_whole_again(self):
        first, second = FakeForge(), FakeForge()
        first.add(1, "closed", updated="t1")
        for number in range(1, 4):
            second.add(number, "closed")
        harness, listing, _, jobs = self.recorded_pair(first, second)
        listing.signals[REPO] = signal()
        harness.sweep.run_once()
        self.assertTrue(harness.sweep._names_job(REPO, listing))
        del harness.forges[REPO]
        harness.sweep.run_once()
        harness.forges[REPO] = second
        harness.sweep._budget = harness.sweep._capacity = 1  # one proposal's worth: the rest are still warming
        harness.sweep.run_once()
        self.assertIsNone(harness.last()[1], "step 2 read every proposal on a budget of one call")
        del jobs[:]
        harness.sweep._budget = harness.sweep._capacity = 1000

        harness.sweep.run_once()

        self.assertTrue(jobs)
        self.assertEqual({job for _, job in jobs}, {forge_budget.JOB_NONE}, "named before step 2 had read it whole")
        self.assertIsNotNone(harness.last()[1])

    def test_a_cut_read_of_a_proposal_the_repository_no_longer_lists_is_forgotten(self):
        harness, forge, listing, _ = self.cut_read("view")
        del forge.proposals[1]
        listing.signals[REPO] = signal(changes=2)

        harness.sweep.run_once()

        self.assertEqual(harness.sweep._cut, {})

    def test_a_held_listing_does_not_stop_a_later_repository_s_per_proposal_reads(self):
        first, second = FakeForge(), FakeForge()
        for forge in (first, second):
            forge.add(1, "open", updated="t1")
        listing = FakeListing(**dict.fromkeys((OTHER_REPO, REPO), signal((1, "t1"))))
        harness = Harness({OTHER_REPO: first, REPO: second}, interval=WIDE, proposal_listing=lambda: listing)
        harness.sweep.run_once()
        # The second repository's listing is unchanged; one proposal is left to read again.
        del harness.sweep._cache[("github.com", "acme/infra", 1)]
        listing.signals[OTHER_REPO] = signal((1, "t1"), changes=1)
        first.fail["list"] = held()
        calls = len(second.calls)

        with self.assertLogs(LOGGER_NAME, level="INFO"):
            harness.sweep.run_once()

        self.assertNotIn("list", second.calls[calls:])
        self.assertIn("reviews", second.calls[calls:], "a held listing stopped another repository's per-proposal reads")

    def test_the_next_sweep_starts_at_the_repository_the_hold_stopped(self):
        hosts = ("a.example.com", "b.example.com", "c.example.com")
        forges = {f"fake:{host}/acme/infra": FakeForge(host=host) for host in hosts}
        order: list[str] = []
        for host, forge in zip(hosts, forges.values()):
            forge.add(1, "open")
            forge.before_page = lambda page, host=host: order.append(host)
        harness = Harness(forges, interval=WIDE)
        second = forges[f"fake:{hosts[1]}/acme/infra"]
        second.fail["list"] = held()
        harness.sweep.run_once()
        self.assertEqual(order, ["a.example.com", "c.example.com"])
        second.fail.clear()
        del order[:]

        harness.sweep.run_once()
        self.assertEqual(order, ["b.example.com", "c.example.com", "a.example.com"])
        del order[:]
        harness.sweep.run_once()
        self.assertEqual(order, list(hosts), "a sweep no hold stopped starts at the head again")

    def test_a_held_repository_that_left_the_list_gives_its_place_to_the_next_in_order(self):
        hosts = ("a.example.com", "b.example.com", "c.example.com")
        forges = {f"fake:{host}/acme/infra": FakeForge(host=host) for host in hosts}
        order: list[str] = []
        for host, forge in zip(hosts, forges.values()):
            forge.add(1, "open")
            forge.before_page = lambda page, host=host: order.append(host)
        harness = Harness(forges, interval=WIDE)
        forges[f"fake:{hosts[1]}/acme/infra"].fail["list"] = held()
        harness.sweep.run_once()
        del forges[f"fake:{hosts[1]}/acme/infra"]
        del order[:]

        harness.sweep.run_once()

        self.assertEqual(order, ["c.example.com", "a.example.com"])

    def test_a_held_step_two_keeps_the_outcomes_reading_and_the_connection(self):
        forge, other = FakeForge(), FakeForge()
        forge.add(1, "merged")
        forge.add(2, "merged")
        other.add(1, "merged")
        harness = Harness({OTHER_REPO: other, REPO: forge}, interval=WIDE)
        forge.fail["view"] = lambda number: held() if number == 2 else None

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        outcomes, details = harness.last()
        self.assertEqual(outcomes.merged, 3)
        self.assertIsNone(details)
        self.assertEqual(self.health(harness), {"fake": {"ok": 2}})
        self.assertEqual(harness.metrics.failures, ["held"])
        self.assertEqual(forge.calls.count("view"), 1, "step 2 went on after the hold")
        self.assertEqual(harness.sweep._paused, {}, "a hold paused the quota as a spent one")

        forge.fail.clear()
        harness.sweep.run_once()
        self.assertEqual(harness.last()[1].buckets["merged"][math.inf], 3)


    def test_a_hold_ends_step_two_of_a_kept_listing_on_that_quota(self):
        first, second = FakeForge(), FakeForge()
        for forge in (first, second):
            forge.add(1, "merged")
        harness, listing = self.named_pair(first, second)
        # A proposal's update time moved in each: step 2 reads it again over the kept listing.
        for forge in (first, second):
            forge.proposals[1]["updated"] = "2026-12-09T00:00:00Z"
        for kept in harness.sweep._kept.values():
            kept.proposals[0]["updated"] = "2026-12-09T00:00:00Z"
        harness.clock.now += vcs_readings.VCS_READINGS_TTL_SECONDS
        first.fail["view"] = held()
        calls = len(second.calls)

        harness.sweep.run_once()

        self.assertEqual(len(second.calls), calls, "step 2 of a repository on the held quota went on")
        self.assertEqual(harness.metrics.failures[-2:], ["held", "held"])
        self.assertEqual(harness.sweep._resume, OTHER_REPO)


class _HoldingTransport(FakeTransport):
    """A transport whose named routes raise what `failures` queues for them, a call at a time, as the
    budget's `MeteredTransport` raises a hold before the forge is asked; each call is recorded with its job."""

    def __init__(self, forge, budget, failures, jobs):
        super().__init__(forge)
        self._budget, self._failures, self._jobs = budget, failures, jobs

    def api(self, method, path, **kwargs):
        self._jobs.append((path, self._budget.job))
        queued = self._failures.get(path)
        if queued:
            failure = queued.pop(0) if isinstance(queued, list) else queued()
            if failure is not None:
                raise failure
        return super().api(method, path, **kwargs)


class ListingHoldWaitTest(unittest.TestCase):
    """A named step-1 call the budget holds for a short time is waited for; any other hold is as before."""

    def world(self, *forges, shared=True, proposals=1):
        """A harness over one or two repositories on one quota, read whole once; the first's transport
        raises what `failures` queues, and `sleeps` is every wait the sweep took, each moving the clock."""
        keys = (OTHER_REPO, REPO)[: len(forges)]
        for forge in forges:
            for number in range(1, proposals + 1):
                forge.add(number, "merged")
        listing = FakeListing(**{key: signal() for key in keys}) if shared else None
        budget = JobRecorder()
        harness = Harness(
            dict(zip(keys, forges)), interval=WIDE, budget=budget, proposal_listing=(lambda: listing) if shared else None
        )
        failures: dict[str, object] = {}
        jobs: list[tuple[str, str]] = []
        sleeps: list[float] = []
        first = forges[0]
        harness.sweep._transport_for = lambda forge, repo: (
            _HoldingTransport(forge, budget, failures, jobs) if forge is first else FakeTransport(forge)
        )

        def sleep(seconds):
            sleeps.append(seconds)
            harness.clock.now += seconds

        harness.sweep._sleep = sleep
        harness.sweep.run_once()
        del jobs[:], harness.metrics.failures[:]
        if shared:
            for key in keys:
                listing.signals[key] = signal(changes=1)
        return harness, failures, jobs, sleeps

    def hold(self, harness, seconds):
        return forge_budget.held(harness.clock.now + seconds)

    def test_a_short_hold_of_a_listing_is_waited_out_and_the_listing_made(self):
        for seconds in (3, vcs_readings.VCS_READINGS_HOLD_WAIT_SECONDS):
            with self.subTest(seconds=seconds):
                forge = FakeForge()
                harness, failures, jobs, sleeps = self.world(forge)
                forge.add(2, "merged")
                failures["list"] = [self.hold(harness, seconds)]
                readings = len(harness.metrics.readings)

                with self.assertNoLogs(LOGGER_NAME, level="WARNING"), self.assertLogs(LOGGER_NAME, level="INFO") as logs:
                    harness.sweep.run_once()

                self.assertEqual(sleeps, [seconds])
                self.assertEqual(
                    [job for path, job in jobs if path == "list"], [forge_budget.JOB_READINGS_LISTING] * 2
                )
                self.assertEqual(forge.calls.count("list"), 2, "the forge was asked for the held call")
                self.assertEqual(harness.metrics.failures, [])
                self.assertEqual(len(harness.metrics.readings), readings + 1)
                self.assertEqual(harness.last()[0].merged, 2)
                self.assertEqual((harness.sweep._held, harness.sweep._resume), (set(), None))
                self.assertIn(f"waited {seconds}s for 1 listing calls", "".join(logs.output))

    def test_a_hold_whose_time_has_passed_waits_the_floor(self):
        forge = FakeForge()
        harness, failures, jobs, sleeps = self.world(forge)
        failures["list"] = [self.hold(harness, -5)]

        harness.sweep.run_once()

        self.assertEqual(sleeps, [vcs_readings.VCS_READINGS_HOLD_WAIT_FLOOR_SECONDS])
        self.assertEqual(harness.metrics.failures, [])

    def test_a_hold_longer_than_the_bound_ends_the_listings_on_that_quota(self):
        first, second = FakeForge(), FakeForge()
        harness, failures, jobs, sleeps = self.world(first, second)
        calls = len(second.calls)
        failures["list"] = [self.hold(harness, vcs_readings.VCS_READINGS_HOLD_WAIT_SECONDS + 1)]

        harness.sweep.run_once()

        self.assertEqual(sleeps, [])
        self.assertEqual([path for path, _ in jobs], ["list"], "the held listing was asked again")
        self.assertEqual(len(second.calls), calls, "a repository on the held quota was asked")
        self.assertEqual(harness.metrics.failures, ["held", "held"])
        self.assertEqual(harness.sweep._resume, OTHER_REPO)

    def test_a_listing_held_again_and_again_stops_at_the_sweep_s_bound(self):
        first, second = FakeForge(), FakeForge()
        harness, failures, jobs, sleeps = self.world(first, second)
        calls = len(second.calls)
        wait = vcs_readings.VCS_READINGS_HOLD_WAIT_SECONDS
        failures["list"] = lambda: self.hold(harness, wait)

        harness.sweep.run_once()

        self.assertEqual(sum(sleeps), vcs_readings.VCS_READINGS_SWEEP_HOLD_WAIT_SECONDS)
        self.assertEqual(len(sleeps), vcs_readings.VCS_READINGS_SWEEP_HOLD_WAIT_SECONDS // wait)
        self.assertEqual(len(second.calls), calls, "a repository on the held quota was asked")
        self.assertEqual(harness.metrics.failures, ["held", "held"])

        # The bound is one sweep's: the next sweep waits again.
        del sleeps[:], harness.metrics.failures[:]
        failures["list"] = [self.hold(harness, 2)]
        harness.sweep.run_once()
        self.assertEqual(sleeps, [2])
        self.assertEqual(harness.metrics.failures, [])

    def test_the_forge_s_refusal_of_a_named_listing_is_not_waited_for(self):
        first, second = FakeForge(), FakeForge()
        harness, failures, jobs, sleeps = self.world(first, second)
        # The forge's own refusal, naming a time as near as a hold the sweep would wait for.
        refusal = WorkspaceError("slow down", status=429, code="FORGE_RATE_LIMITED", retry_at=int(harness.clock.now) + 3)
        self.assertFalse(forge_budget.held_by_broker(refusal))
        failures["list"] = [refusal]

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            harness.sweep.run_once()

        self.assertEqual(sleeps, [])
        self.assertEqual([path for path, _ in jobs], ["list"])
        self.assertEqual(harness.metrics.failures, ["rate_limited"])
        self.assertEqual(second.calls.count("list"), 2, "a forge refusal ended the listings of the quota")
        health = {f.provider: dict(f.repositories) for f in harness.metrics.forge_health[-1]}
        self.assertEqual(health, {"fake": {"ok": 1, "rate_limited": 1}})

    def test_a_held_tally_is_waited_out_as_the_listing_job(self):
        forge = FakeForge()
        harness, failures, jobs, sleeps = self.world(forge, proposals=1101)
        failures["tally"] = [self.hold(harness, 4)]

        harness.sweep.run_once()

        self.assertEqual(sleeps, [4])
        self.assertEqual([job for path, job in jobs if path == "tally"], [forge_budget.JOB_READINGS_LISTING] * 2)
        self.assertEqual({job for path, job in jobs if path == "list"}, {forge_budget.JOB_READINGS_LISTING})
        self.assertEqual(harness.last()[0].merged, 1101)
        self.assertEqual(harness.metrics.failures, ["truncated"])

    def test_a_short_hold_of_step_two_is_not_waited_for(self):
        forge = FakeForge()
        harness, failures, jobs, sleeps = self.world(forge)
        forge.add(2, "merged")
        failures["view"] = [self.hold(harness, 3)]

        harness.sweep.run_once()

        self.assertEqual(sleeps, [])
        self.assertEqual([job for path, job in jobs if path == "view"], [forge_budget.JOB_READINGS_SWEEP])
        self.assertEqual(harness.metrics.failures, ["held"])
        self.assertIsNone(harness.last()[1])

    def test_with_the_shared_listing_off_a_held_listing_is_not_waited_for(self):
        forge = FakeForge()
        harness, failures, jobs, sleeps = self.world(forge, shared=False)
        failures["list"] = [self.hold(harness, 3)]
        readings = len(harness.metrics.readings)

        harness.sweep.run_once()

        self.assertEqual(sleeps, [])
        self.assertEqual(jobs, [("list", forge_budget.JOB_NONE)])
        self.assertEqual(harness.metrics.failures, ["held"])
        self.assertEqual(len(harness.metrics.readings), readings, "a held listing published a reading")

    def test_a_repository_on_its_first_pass_does_not_wait_for_a_held_listing(self):
        forge = FakeForge()
        harness, failures, jobs, sleeps = self.world(forge)
        harness.sweep._whole.clear()  # step 2 has not read it whole: still the first pass
        failures["list"] = [self.hold(harness, 3)]

        harness.sweep.run_once()

        self.assertEqual(sleeps, [])
        self.assertEqual(jobs, [("list", forge_budget.JOB_NONE)])
        self.assertEqual(harness.metrics.failures, ["held"])

    def test_a_sweep_that_is_stopping_does_not_wait(self):
        forge = FakeForge()
        harness, failures, jobs, sleeps = self.world(forge)
        failures["list"] = [self.hold(harness, 3)]
        harness.sweep.stop()

        harness.sweep.run_once()

        self.assertEqual(sleeps, [])
        self.assertEqual(harness.metrics.failures, ["held"])


# The GitHub-shaped quotas of the sweep-against-the-real-budget tests: the
# search quota a listing spends, a minute at a time for each owner, and the
# hourly quota every other call spends.
SEARCH_LIMIT = 30
SEARCH_WINDOW_SECONDS = 60.0
CORE_LIMIT = 5000
CORE_WINDOW_SECONDS = 3600.0
FORGE_CALL_SECONDS = 0.5
SWEEP_SECONDS = 240.0


class _QuotaForge(FakeForge):
    """A forge that names its quotas to the budget as GitHub's adapter does."""

    search_routes = frozenset({"list", "tally"})
    quota_windows = {"search": SEARCH_WINDOW_SECONDS}
    quota_resources = frozenset({"core", "search", "graphql"})
    quota_window_seconds = CORE_WINDOW_SECONDS

    @staticmethod
    def quota_resource(path):
        return "search" if path in _QuotaForge.search_routes else "core"

    @staticmethod
    def quota_scope(path):
        return path.strip("/").split("/", 1)[0].casefold()


class _QuotaWorld:
    """One clock and the forge's two quotas, as its answers report them."""

    def __init__(self):
        self.now = 1_700_000_000.0
        self.search = [self.now, SEARCH_LIMIT]
        self.core = [self.now, CORE_LIMIT]

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, seconds)

    def spend(self, path):
        self.now += FORGE_CALL_SECONDS
        resource = _QuotaForge.quota_resource(path)
        window, limit, seconds = (
            (self.search, SEARCH_LIMIT, SEARCH_WINDOW_SECONDS)
            if resource == "search"
            else (self.core, CORE_LIMIT, CORE_WINDOW_SECONDS)
        )
        if self.now >= window[0] + seconds:
            window[:] = [self.now, limit]
        if window[1] <= 0:
            raise rate_limited()
        window[1] -= 1
        return resource, QuotaReading(limit, window[1], window[0] + seconds)


class _QuotaTransport:
    """What `MeteredTransport` wraps: it reports the quota each answer carried."""

    def __init__(self, world, forge):
        self.world, self.forge = world, forge
        self.reading = self.resource = None

    def quota(self):
        return self.reading

    def resource_quota(self):
        return self.resource

    def retry_after(self):
        return None

    def whoami_path(self):
        return ""

    def whoami(self):
        self.api("GET", "user")
        return self.forge.login

    def api(self, method, path, **kwargs):
        self.forge.calls.append(path)
        self.resource = self.world.spend(path)
        if self.resource[0] == "core":
            self.reading = self.resource[1]


class _SignalForAll:
    """A shared listing with the same signal for every repository, from the `after`-th time it is asked."""

    def __init__(self, after=0):
        self.after, self.asked = after, 0

    def signal(self, key, max_age):
        self.asked += 1
        return signal() if self.asked > self.after else None

    def connection(self, key):
        return None


class SweepUnderTheRealBudgetTest(unittest.TestCase):
    """The sweep's calls counted by the real `ForgeBudget` through `MeteredTransport`."""

    REPOSITORIES = 20
    SWEEPS = 10

    def forges(self):
        forges = {}
        for index in range(self.REPOSITORIES):
            forge = _QuotaForge()
            forge.name = "github"
            forge.add(1, "merged")
            forges[f"github:github.com/acme/r{index:02d}"] = forge
        return forges

    def published(self, named, listing=None, world=None, forges=None):
        """How many of SWEEPS sweeps published the outcomes reading; `self.budget` is the budget that counted them."""
        world = world or _QuotaWorld()
        self.budget = budget = forge_budget.ForgeBudget(clock=world.clock, monotonic=world.clock)
        forges = forges or self.forges()
        metrics = FakeMetrics()
        sweep = ReadingsSweep(
            registry=FakeRegistry(forges),
            transport_for=lambda forge, repo: forge_budget.metered(budget, _QuotaTransport(world, forge), forge, repo),
            metrics=metrics,
            managed_repositories=lambda: frozenset(forges),
            clock=world.clock,
            wall_clock=world.clock,
            sleep=world.sleep,
            budget=budget if named else None,
            proposal_listing=listing,
        )
        whole = 0
        for _ in range(self.SWEEPS):
            before, started = len(metrics.readings), world.now
            with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
                sweep.run_once()
            whole += any(outcomes is not None for outcomes, _ in metrics.readings[before:])
            world.now += max(0.0, SWEEP_SECONDS - (world.now - started))
        return whole

    def test_calls_the_budget_does_not_name_publish_the_outcomes_every_sweep(self):
        self.assertEqual(self.published(named=False), self.SWEEPS)

    def test_with_the_shared_listing_on_the_pass_after_a_start_publishes_at_once_and_every_sweep_after(self):
        listing = _SignalForAll()
        self.assertEqual(self.published(named=True, listing=lambda: listing), self.SWEEPS)

    def test_a_shared_listing_whose_first_pass_ends_after_the_sweep_s_withholds_no_reading(self):
        # The sweep lists every repository before the shared listing has one
        # to compare: the second listing of each, which takes the signal, is
        # the first pass still, and is not held.
        listing = _SignalForAll(after=self.REPOSITORIES)
        self.assertEqual(self.published(named=True, listing=lambda: listing), self.SWEEPS)

    def test_repositories_that_change_every_sweep_are_listed_through_the_budget_s_short_holds(self):
        # Every repository's open proposal has a newer update time before each
        # sweep, in the forge and in the shared listing's signal, so each
        # sweep lists all twenty: as the named priority-2 job once step 2 has
        # read the repository whole. The budget spreads the search quota's
        # calls to its reset and holds some for a few seconds; the sweep waits
        # for those and publishes every sweep.
        world, forges, rows = _QuotaWorld(), self.forges(), {}
        sleeps = []
        world.sleep = lambda seconds, sleep=world.sleep: (sleeps.append(seconds), sleep(seconds))
        listing = _SignalForAll()
        listing.signal = lambda key, max_age: rows[key]
        sweeps = iter(range(self.SWEEPS))

        def moved():
            changes = next(sweeps)
            updated = f"2026-10-01T00:00:{changes:02d}Z"
            for key, forge in forges.items():
                forge.add(2, "open", updated=updated)
                rows[key] = signal((2, updated), changes=changes)
            return listing

        self.assertEqual(self.published(named=True, listing=moved, world=world, forges=forges), self.SWEEPS)
        self.assertEqual({forge.calls.count("list") for forge in forges.values()}, {self.SWEEPS})
        held = self.budget.held_calls().get(forge_budget.PRIORITY_INTAKE, 0)
        self.assertGreater(held, 0, "the budget held no listing, so no hold was waited for")
        self.assertEqual(len(sleeps), held, "each held listing is waited for once")

    # With the shared listing off the sweep lists every repository each
    # sweep: named as priority 4 it could not inside one minute's allowance of
    # the search quota above the reserve, and published nothing.
    def test_with_the_shared_listing_off_the_named_sweep_still_publishes_the_outcomes(self):
        self.assertEqual(self.published(named=True), self.SWEEPS)


class _RecordingTransport(FakeTransport):
    def __init__(self, forge, budget, jobs):
        super().__init__(forge)
        self._budget, self._jobs = budget, jobs

    def api(self, method, path, **kwargs):
        self._jobs.append((path, self._budget.job))
        return super().api(method, path, **kwargs)


BOUND_BASE = datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc)
# One past the walk's bound in the fake forge's order: the open proposal the tests keep there.
PAST_BOUND = 5000


def stamp(seconds: float, form: str = "%Y-%m-%dT%H:%M:%SZ") -> str:
    """An update time `seconds` after a fixed instant, as a forge writes one."""
    return (BOUND_BASE + datetime.timedelta(seconds=seconds)).strftime(form)


class _CreationOrderForge(FakeForge):
    """A forge whose by-author listing is newest created first, whatever the update times."""

    def proposal_list_by_author(self, api, repo, payload):
        answer = super().proposal_list_by_author(api, repo, payload)
        items = sorted(self.proposals.values(), key=lambda p: p["number"], reverse=True)
        start = (payload["page"] - 1) * payload["limit"]
        batch = [{k: v for k, v in p.items() if k != "source"} for p in items[start : start + payload["limit"]]]
        return {**answer, "proposals": batch, "count": len(batch)}


class _OpenListingForge(FakeForge):
    """A `FakeForge` that also answers the shared listing's read of the open proposals."""

    def proposal_list(self, api, repo, payload):
        rows = [dict(p) for p in self.proposals.values() if p["state"] == "open"] if payload["page"] == 1 else []
        return {"proposals": rows, "count": len(rows), "truncated": False}


class TruncatedSharedListingTest(unittest.TestCase):
    """Step 1 with the shared listing on, in a repository past the walk's bound.

    The shared listing's signal names every open proposal; the walk shows the
    most recently updated thousand of every state. An open proposal older
    than those is in the signal and never in the walk.
    """

    WALKED = 1100

    def world(self, forge=None, old=stamp(0)):
        """A repository of WALKED merged proposals, #n updated n seconds in, and open #PAST_BOUND updated at `old`."""
        forge = forge or FakeForge(http_user=True)
        for number in range(1, self.WALKED + 1):
            forge.add(number, "merged", updated=stamp(number))
        forge.add(PAST_BOUND, "open", updated=old)
        self.forge = forge
        self.listing = FakeListing(**{REPO: signal((PAST_BOUND, old))})
        self.budget = JobRecorder()
        self.harness = Harness({REPO: forge}, interval=WIDE, budget=self.budget, proposal_listing=lambda: self.listing)
        self.jobs: list[tuple[str, str]] = []
        self.harness.sweep._transport_for = lambda forge, repo: _RecordingTransport(forge, self.budget, self.jobs)
        return forge

    def sweep(self, times=1):
        for _ in range(times):
            self.harness.clock.now += vcs_readings.VCS_READINGS_TTL_SECONDS
            self.harness.sweep.run_once()

    def lists(self):
        """How many listing walks the sweep has made: each is the bound's pages."""
        pages = self.forge.calls.count("list")
        self.assertEqual(pages % vcs_readings.VCS_READINGS_MAX_PAGES, 0)
        return pages // vcs_readings.VCS_READINGS_MAX_PAGES

    def walked(self):
        return {p["number"] for p in self.harness.sweep._kept[REPO].proposals}

    def test_the_walk_stops_before_the_old_open_proposal(self):
        self.world()
        self.sweep()
        self.assertEqual(self.harness.metrics.failures, ["truncated"])
        self.assertEqual(len(self.walked()), vcs_readings.VCS_READINGS_MAX_PAGES * providers.MAX_PAGE_SIZE)
        self.assertNotIn(PAST_BOUND, self.walked())
        self.assertEqual(self.harness.last()[0].open, 1, "the tally counts the open proposal the walk does not show")

    def test_an_open_proposal_past_the_bound_does_not_have_the_repository_listed_every_sweep(self):
        self.world()

        self.sweep(4)

        self.assertEqual(self.lists(), 1, "an unchanged repository past the bound was listed again")
        self.assertEqual(self.forge.calls.count("tally"), 1, "an unchanged repository past the bound was tallied again")
        self.assertEqual(len(self.harness.metrics.readings), 4)
        self.assertEqual(self.harness.last()[0].open, 1)

    def test_the_calls_of_a_repository_past_the_bound_name_the_readings_jobs(self):
        self.world()
        self.sweep(2)
        self.assertTrue(self.harness.sweep._names_job(REPO, self.listing), "its calls still name no job")
        del self.jobs[:]
        self.forge.add(PAST_BOUND + 1, "closed", updated=stamp(self.WALKED + 1))
        self.listing.signals[REPO] = signal((PAST_BOUND, stamp(0)), changes=1)

        self.sweep()

        self.assertEqual({job for path, job in self.jobs if path in ("list", "tally")}, {forge_budget.JOB_READINGS_LISTING})
        self.assertEqual(
            {job for path, job in self.jobs if path in ("reviews", "view", "commits", "closer")},
            {forge_budget.JOB_READINGS_SWEEP},
        )

    def test_a_change_to_a_repository_past_the_bound_is_listed_once(self):
        new = stamp(self.WALKED + 60)

        def updated(test):
            test.forge.proposals[PAST_BOUND]["updated"] = new
            return signal((PAST_BOUND, new))

        def closed(test):
            test.forge.proposals[PAST_BOUND].update(state="closed", updated=new)
            return signal()

        def opened(test):
            test.forge.add(PAST_BOUND + 1, "open", updated=new)
            return signal((PAST_BOUND, stamp(0)), (PAST_BOUND + 1, new))

        def came_and_went(test):
            test.forge.add(PAST_BOUND + 1, "merged", updated=new)
            return signal((PAST_BOUND, stamp(0)), changes=1)

        changes = {
            "the old open proposal was updated": (updated, {PAST_BOUND}, (1, self.WALKED, 0), 1),
            "the old open proposal was closed": (closed, {PAST_BOUND}, (0, self.WALKED, 1), 1),
            "a proposal was opened": (opened, {PAST_BOUND + 1}, (2, self.WALKED, 0), 1),
            # Nothing in the rows says the listing showed it, so one more follows (`_held_by`).
            "a proposal came and went between two refreshes": (came_and_went, {PAST_BOUND + 1}, (1, self.WALKED + 1, 0), 2),
        }
        for what, (change, shown, counts, listings) in changes.items():
            with self.subTest(what):
                self.world()
                self.sweep(2)
                self.assertEqual(self.lists(), 1, "not settled before the change")

                self.listing.signals[REPO] = change(self)
                self.sweep()

                self.assertEqual(self.lists(), 2)
                self.assertLessEqual(shown, self.walked())
                outcomes = self.harness.last()[0]
                self.assertEqual((outcomes.open, outcomes.merged, outcomes.closed), counts)
                self.sweep(3)
                self.assertEqual(self.lists(), 1 + listings, "listed again for the same change")

    def test_a_change_to_an_open_proposal_inside_the_walk_is_listed_once(self):
        forge = self.world()
        inside, before, after = PAST_BOUND + 1, stamp(self.WALKED + 1), stamp(self.WALKED + 60)
        forge.add(inside, "open", updated=before)
        self.listing.signals[REPO] = signal((PAST_BOUND, stamp(0)), (inside, before))
        self.sweep(2)
        self.assertEqual(self.lists(), 1, "not settled before the change")
        forge.proposals[inside]["updated"] = after
        self.listing.signals[REPO] = signal((PAST_BOUND, stamp(0)), (inside, after))

        self.sweep(3)

        self.assertEqual(self.lists(), 2)
        kept = {p["number"]: p["updated"] for p in self.harness.sweep._kept[REPO].proposals}
        self.assertEqual(kept[inside], after)

    def test_an_open_proposal_updated_at_the_very_time_the_walk_ends_at_is_past_the_bound(self):
        # #101 is the last proposal the walk reads; the open one carries the
        # same update time and the forge serves it after.
        last = self.WALKED - vcs_readings.VCS_READINGS_MAX_PAGES * providers.MAX_PAGE_SIZE + 1
        self.world(old=stamp(last))

        self.sweep(3)

        self.assertEqual(min(self.walked()), last)
        self.assertNotIn(PAST_BOUND, self.walked())
        self.assertEqual(self.lists(), 1)

    def test_update_times_that_tie_through_the_walk_change_nothing(self):
        forge = FakeForge(http_user=True)
        for number in range(1, self.WALKED + 1):
            forge.add(number, "merged", updated=stamp(60))
        forge.add(PAST_BOUND, "open", updated=stamp(60))
        self.forge = forge
        self.listing = FakeListing(**{REPO: signal((PAST_BOUND, stamp(60)))})
        self.harness = Harness({REPO: forge}, interval=WIDE, proposal_listing=lambda: self.listing)

        self.sweep(3)

        self.assertNotIn(PAST_BOUND, self.walked())
        self.assertEqual(self.lists(), 1)

    def test_a_signal_s_proposal_newer_than_the_walk_s_oldest_that_the_listing_lacks_is_not_kept(self):
        # The broker adds a proposal to the shared listing as it opens it;
        # the forge's own listing can show it later. One second newer than
        # the oldest proposal the walk read: the walk would have shown it.
        forge = self.world()
        last = self.WALKED - vcs_readings.VCS_READINGS_MAX_PAGES * providers.MAX_PAGE_SIZE + 1
        new = PAST_BOUND + 1
        self.listing.signals[REPO] = signal((PAST_BOUND, stamp(0)), (new, stamp(last + 1)))

        self.sweep(3)

        self.assertEqual(self.lists(), 3, "a listing short of the signal's proposal was called current")
        self.assertFalse(self.harness.sweep._names_job(REPO, self.listing))
        forge.add(new, "open", updated=stamp(self.WALKED + 60))
        self.listing.signals[REPO] = signal((PAST_BOUND, stamp(0)), (new, stamp(self.WALKED + 60)), changes=1)
        self.sweep(3)
        self.assertEqual(self.lists(), 4)
        self.assertIn(new, self.walked())

    def test_a_listing_that_does_not_show_yet_a_proposal_past_the_bound_the_signal_saw_leave_is_listed_once_more(self):
        # The shared listing's refresh saw the old open proposal close; the
        # sweep's own listing comes from an index that has not caught up, where
        # it is still open and past the bound.
        forge = self.world()
        self.sweep(2)
        self.listing.signals[REPO] = signal(changes=1)

        self.sweep()

        self.assertEqual(self.lists(), 2)
        self.assertIsNone(self.harness.sweep._kept[REPO].signal, "a listing behind the signal was called current")
        forge.proposals[PAST_BOUND].update(state="closed", updated=stamp(self.WALKED + 60))
        self.sweep(3)
        self.assertEqual(self.lists(), 3)
        self.assertIn(PAST_BOUND, self.walked())
        self.assertEqual(self.harness.last()[0].closed, 1)

    def test_the_two_listings_may_write_the_update_time_differently(self):
        # The shared listing and the sweep read different routes of a forge
        # (GitLab: GraphQL and REST), which can write one instant two ways.
        forms = {
            "an offset": "%Y-%m-%dT%H:%M:%S+00:00",
            "fractions of a second": "%Y-%m-%dT%H:%M:%S.000Z",
        }
        for what, form in forms.items():
            with self.subTest(what):
                self.world()
                self.listing.signals[REPO] = signal((PAST_BOUND, stamp(0, form)))
                self.sweep(3)
                self.assertEqual(self.lists(), 1)

    def test_an_update_time_that_cannot_be_read_is_not_called_past_the_bound(self):
        cases = {
            "the signal's": (None, "some time ago"),
            "a walked proposal's": ("not a time", stamp(0)),
        }
        for what, (walked, row) in cases.items():
            with self.subTest(what):
                forge = self.world()
                if walked:
                    forge.proposals[self.WALKED]["updated"] = walked
                self.listing.signals[REPO] = signal((PAST_BOUND, row))
                self.sweep(3)
                self.assertEqual(self.lists(), 3)

    def test_a_clamping_server_s_walk_past_its_bound_settles_too(self):
        forge = self.world(FakeForge(host="gitea.example.com", login="kube-agents", clamp=50, http_user=True))

        self.sweep(3)

        self.assertEqual(forge.calls.count("list"), vcs_readings.VCS_READINGS_MAX_PROPOSALS_GITEA // 50)
        self.assertEqual(len(self.walked()), vcs_readings.VCS_READINGS_MAX_PROPOSALS_GITEA)
        self.assertNotIn(PAST_BOUND, self.walked())
        self.assertTrue(self.harness.sweep._names_job(REPO, self.listing))

    def test_a_forge_that_lists_in_another_order_settles_when_the_proposal_is_older_than_all_it_walked(self):
        # Newest created first: the open proposal is the oldest created, and
        # was updated before every proposal the walk read.
        forge = _CreationOrderForge(http_user=True)
        for number in range(2, self.WALKED + 2):
            forge.add(number, "merged", updated=stamp(3000 - number))
        forge.add(1, "open", updated=stamp(0))
        self.forge = forge
        self.listing = FakeListing(**{REPO: signal((1, stamp(0)))})
        self.harness = Harness({REPO: forge}, interval=WIDE, proposal_listing=lambda: self.listing)

        self.sweep(3)

        self.assertNotIn(1, self.walked())
        self.assertEqual(self.lists(), 1)

    def test_a_forge_that_lists_in_another_order_is_listed_while_a_walked_proposal_is_older(self):
        # Newest created first, so the last proposal the walk reads is not the
        # one updated longest ago, and a proposal the listing lacks that was
        # updated after any walked one may be one the forge does not show yet.
        forge = _CreationOrderForge(http_user=True)
        for number in range(2, self.WALKED + 2):
            forge.add(number, "merged", updated=stamp(number))
        last = self.WALKED + 2 - vcs_readings.VCS_READINGS_MAX_PAGES * providers.MAX_PAGE_SIZE
        forge.proposals[last]["updated"] = stamp(9000)
        self.forge = forge
        self.listing = FakeListing(**{REPO: signal((PAST_BOUND, stamp(8000)))})
        self.harness = Harness({REPO: forge}, interval=WIDE, proposal_listing=lambda: self.listing)

        self.sweep(3)

        self.assertEqual(self.harness.sweep._kept[REPO].proposals[-1]["number"], last)
        self.assertEqual(self.lists(), 3, "a listing short of the signal's proposal was called current")

    def test_a_listing_that_is_whole_is_never_excused_a_proposal_it_lacks(self):
        # Not past the bound: every proposal the forge has is in the listing,
        # so one the signal names and the listing lacks is one not shown yet,
        # however old its update time.
        forge = FakeForge(http_user=True)
        for number in range(1, 4):
            forge.add(number, "merged", updated=stamp(number))
        self.forge = forge
        self.listing = FakeListing(**{REPO: signal((PAST_BOUND, stamp(0)))})
        self.harness = Harness({REPO: forge}, interval=WIDE, proposal_listing=lambda: self.listing)

        self.sweep(3)

        self.assertEqual(forge.calls.count("list"), 3)
        self.assertIsNone(self.harness.sweep._kept[REPO].signal)
        self.assertEqual(self.harness.metrics.failures, [])

    def test_a_settled_repository_past_the_bound_is_still_listed_again_after_a_day(self):
        forge = self.world()
        self.sweep(2)
        self.assertEqual(self.lists(), 1, "not settled")
        # A comment on a merged proposal moves nothing in the open set.
        forge.proposals[self.WALKED]["updated"] = stamp(self.WALKED + 60)
        self.harness.clock.now += vcs_readings.VCS_READINGS_BACKSTOP_SECONDS

        self.sweep()

        self.assertEqual(self.lists(), 2)
        self.assertEqual(self.harness.sweep._kept[REPO].proposals[0]["updated"], stamp(self.WALKED + 60))
        self.sweep(2)
        self.assertEqual(self.lists(), 2, "the backstop counts from the last listing")

    def settled_and_a_day_old(self):
        """A repository past the bound that the sweep has settled, listed a day ago, its signal as it was."""
        forge = self.world()
        self.sweep(2)
        self.assertEqual((self.lists(), forge.calls.count("tally")), (1, 1), "not settled")
        self.assertTrue(self.harness.sweep._names_job(REPO, self.listing))
        del self.harness.metrics.failures[:]
        self.harness.clock.now += vcs_readings.VCS_READINGS_BACKSTOP_SECONDS
        return forge

    def counts(self):
        outcomes = self.harness.last()[0]
        return outcomes and (outcomes.open, outcomes.merged, outcomes.closed)

    def test_a_held_tally_of_a_listing_due_by_its_age_alone_gives_the_kept_counts(self):
        forge = self.settled_and_a_day_old()
        kept = self.harness.sweep._kept[REPO]
        listed_at = kept.listed_at
        # A comment on a merged proposal: only the listing made now shows it.
        commented = stamp(self.WALKED + 60)
        forge.proposals[self.WALKED]["updated"] = commented
        forge.fail["tally"] = held()
        readings = len(self.harness.metrics.readings)

        with self.assertLogs(LOGGER_NAME, level="INFO") as logs:
            self.sweep()

        self.assertEqual(self.lists(), 2)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("held the sweep's listing calls", logs.output[0])
        self.assertEqual(len(self.harness.metrics.readings), readings + 1)
        self.assertEqual(self.counts(), (1, self.WALKED, 0), "a held tally withheld counts the shared listing confirms")
        self.assertEqual(self.harness.metrics.failures, ["truncated"])
        self.assertIsNotNone(self.harness.last()[1], "the details reading was withheld")
        record = self.harness.sweep._cache[("github.com", "acme/infra", self.WALKED)]
        self.assertEqual(record.updated, commented, "step 2 did not go on over the listing just made")
        (report,) = self.harness.metrics.forge_health[-1]
        self.assertEqual(report.repositories, (("ok", 1),))
        self.assertIs(self.harness.sweep._kept[REPO], kept, "a listing with no tally of its own was kept")
        self.assertEqual(kept.listed_at, listed_at)

        # Still due: the next sweep lists and tallies, and that one is kept.
        forge.fail.clear()
        forge.proposals[PAST_BOUND - 1] = dict(forge.proposals[1], number=PAST_BOUND - 1, updated=stamp(self.WALKED + 61))
        self.sweep()
        self.assertEqual((self.lists(), forge.calls.count("tally")), (3, 3))
        self.assertEqual(self.counts(), (1, self.WALKED + 1, 0))
        self.assertGreater(self.harness.sweep._kept[REPO].listed_at, listed_at)
        self.sweep(2)
        self.assertEqual(self.lists(), 3, "the backstop counts from the last listing that was tallied")

    def test_a_held_tally_of_a_changed_listing_withholds_the_outcomes_reading(self):
        forge = self.settled_and_a_day_old()
        forge.add(PAST_BOUND + 1, "merged", updated=stamp(self.WALKED + 60))
        self.listing.signals[REPO] = signal((PAST_BOUND, stamp(0)), changes=1)
        forge.fail["tally"] = held()

        with self.assertLogs(LOGGER_NAME, level="INFO"):
            self.sweep()

        self.assertEqual(self.lists(), 2)
        self.assertIsNone(self.counts(), "the kept counts of a changed repository were published")
        self.assertEqual(self.harness.metrics.failures, ["truncated", "held"])

    def test_a_tally_the_forge_refuses_withholds_the_outcomes_reading_though_the_listing_is_confirmed(self):
        forge = self.settled_and_a_day_old()
        kept = self.harness.sweep._kept[REPO]
        forge.fail["tally"] = rate_limited()

        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            self.sweep()

        self.assertEqual(self.lists(), 2)
        self.assertIsNone(self.counts(), "kept counts stood in for a tally the forge refused")
        self.assertEqual(self.harness.metrics.failures, ["truncated", "rate_limited"])
        self.assertIs(self.harness.sweep._kept[REPO], kept)

    def test_the_real_budget_s_hold_of_a_tally_due_by_its_age_alone_gives_the_kept_counts(self):
        # GitHub's quotas, counted by the real budget: the listing and the
        # tally spend an owner's search quota. Other work takes that quota to
        # the share kept for priority 1 while the walk is on its last pages,
        # so the budget holds the tally until the quota resets.
        world = _QuotaWorld()
        budget = forge_budget.ForgeBudget(clock=world.clock, monotonic=world.clock)
        forge = _QuotaForge()
        forge.name = "github"
        for number in range(1, self.WALKED + 1):
            forge.add(number, "merged", updated=stamp(number))
        listing, metrics = _SignalForAll(), FakeMetrics()
        sweep = ReadingsSweep(
            registry=FakeRegistry({GITHUB_REPO: forge}),
            transport_for=lambda forge, repo: forge_budget.metered(budget, _QuotaTransport(world, forge), forge, repo),
            metrics=metrics,
            managed_repositories=lambda: frozenset({GITHUB_REPO}),
            clock=world.clock,
            wall_clock=world.clock,
            sleep=world.sleep,
            interval=WIDE,
            budget=budget,
            proposal_listing=lambda: listing,
        )
        for _ in range(2):
            sweep.run_once()
            world.now += SWEEP_SECONDS
        self.assertTrue(sweep._names_job(GITHUB_REPO, listing))
        self.assertEqual(forge.calls.count("tally"), 1, "not settled")
        del metrics.failures[:]
        world.now += vcs_readings.VCS_READINGS_BACKSTOP_SECONDS
        last = vcs_readings.VCS_READINGS_MAX_PAGES

        def spent_by_other_work(page):
            if page == last - 1:
                world.search[:] = [world.now, forge_budget.reserve(SEARCH_LIMIT) + 1]

        forge.before_page = spent_by_other_work
        held_before = budget.held_calls().get(forge_budget.PRIORITY_INTAKE, 0)

        sweep.run_once()

        self.assertEqual(forge.calls.count("list"), 2 * last)
        self.assertGreater(budget.held_calls().get(forge_budget.PRIORITY_INTAKE, 0), held_before)
        self.assertEqual(forge.calls.count("tally"), 1, "a held tally was sent to the forge")
        outcomes = metrics.readings[-1][0]
        self.assertIsNotNone(outcomes, "a held tally withheld counts the shared listing confirms")
        self.assertEqual((outcomes.open, outcomes.merged, outcomes.closed), (0, self.WALKED, 0))
        self.assertEqual(metrics.failures, ["truncated"])

    def test_the_real_shared_listing_s_signal_settles_a_repository_past_the_bound(self):
        forge = _OpenListingForge(http_user=True)
        self.world(forge)
        clock = self.harness.clock
        real = proposal_listing.ProposalListing(
            registry=FakeRegistry({REPO: forge}),
            transport_for=lambda forge, repo: FakeTransport(forge),
            managed_repositories=lambda: [REPO],
            budget=None,
            clock=clock,
            monotonic=clock,
        )
        self.listing = real
        real.run_pass()
        self.assertEqual(real.signal(REPO, 3600).rows, frozenset({(PAST_BOUND, stamp(0))}))

        self.sweep(3)

        self.assertEqual(self.lists(), 1, "an unchanged repository past the bound was listed again")
        self.assertTrue(self.harness.sweep._names_job(REPO, real))
        # The old proposal closes, and the next refresh sees it leave.
        forge.proposals[PAST_BOUND].update(state="closed", updated=stamp(self.WALKED + 60))
        real.run_pass()
        self.sweep(3)
        self.assertEqual(self.lists(), 2)
        self.assertIn(PAST_BOUND, self.walked())
        outcomes = self.harness.last()[0]
        self.assertEqual((outcomes.open, outcomes.closed), (0, 1))


class StockoutProposalsTest(unittest.TestCase):
    def test_is_stockout_branch_classifies_prefix_and_edge_cases(self):
        self.assertTrue(vcs_readings.is_stockout_branch("platform-agent/remediate-stockout-frontend"))
        self.assertTrue(vcs_readings.is_stockout_branch("platform-agent/remediate-stockout-"))
        self.assertFalse(vcs_readings.is_stockout_branch(""))
        self.assertFalse(vcs_readings.is_stockout_branch(None))
        self.assertFalse(vcs_readings.is_stockout_branch("platform-agent/remediate-drift-frontend"))
        self.assertFalse(vcs_readings.is_stockout_branch("PLATFORM-AGENT/remediate-stockout-frontend"))
        self.assertFalse(vcs_readings.is_stockout_branch("feature/platform-agent/remediate-stockout-frontend"))

    def test_sweep_counts_stockout_proposals_by_state_without_extra_calls(self):
        forge = FakeForge()
        forge.add(1, "open", source="platform-agent/remediate-stockout-api")
        forge.add(2, "merged", source="platform-agent/remediate-stockout-worker")
        forge.add(3, "merged", source="platform-agent/remediate-stockout-batch")
        forge.add(4, "closed", source="platform-agent/remediate-stockout-checkout")
        forge.add(5, "open", source="platform-agent/fix-hpa-api")
        forge.add(6, "merged", source="platform-agent/drift-remediation")
        harness = Harness({REPO: forge}, interval=WIDE)
        harness.sweep.run_once()
        self.assertEqual(1, len(harness.metrics.readings))
        _, details = harness.metrics.readings[0]
        self.assertEqual({"open": 1, "merged": 2, "closed": 1}, details.stockout_proposals)
        # Step 2 only called reviews, view, commits (and closer for closed PR #4) — no extra branch-lookup calls.
        self.assertEqual(6, forge.calls.count("view"))

    def test_all_forge_proposal_translators_expose_source_for_stockout_classification(self):
        import json
        from test_providers_contract import Recorded, fixtures_dir

        stockout_branch = f"{vcs_readings.STOCKOUT_BRANCH_PREFIX}payments"
        checked = 0
        for cls in sorted(providers.AVAILABLE, key=lambda c: c.name):
            directory = fixtures_dir(cls)
            config_file = directory / "config.json"
            config = json.loads(config_file.read_text()) if config_file.is_file() else {}
            raw_text = (directory / "proposal-view.json").read_text()
            fixture = json.loads(raw_text)
            for forge in cls.for_config(config):
                with self.subTest(forge=cls.name):
                    answer = forge.proposal_view(
                        Recorded(fixture["responses"]), "acme/infra", dict(fixture["payload"])
                    )
                    original_source = answer["proposal"]["source"]
                    self.assertTrue(original_source, f"{cls.name} proposal_view returned empty source")
                    self.assertFalse(vcs_readings.is_stockout_branch(original_source))

                    mutated = json.loads(raw_text.replace(original_source, stockout_branch))
                    mutated_answer = forge.proposal_view(
                        Recorded(mutated["responses"]), "acme/infra", dict(mutated["payload"])
                    )
                    self.assertEqual(stockout_branch, mutated_answer["proposal"]["source"])
                    self.assertTrue(vcs_readings.is_stockout_branch(mutated_answer["proposal"]["source"]))
                    checked += 1
        self.assertGreaterEqual(checked, len(providers.AVAILABLE))


class SignalTimesAreInstants(unittest.TestCase):
    """The shared listing can date a row to the second (a combined request) where step 1's listing dates it to the millisecond."""

    def test_a_listing_dated_to_the_millisecond_agrees_with_a_signal_dated_to_the_second(self):
        proposals = [{"number": 1, "state": "open", "updated": "2026-12-01T10:20:30.456Z"}]
        same = signal((1, "2026-12-01T10:20:30Z"))
        self.assertIs(vcs_readings._held_by(same, proposals), same)
        # Another second is another update time.
        self.assertIsNone(vcs_readings._held_by(signal((1, "2026-12-01T10:20:31Z")), proposals))

    def test_mark_time_is_the_instant_in_utc_cut_to_the_second(self):
        self.assertEqual(vcs_readings.mark_time("2026-12-01T10:20:30.999Z"), "2026-12-01T10:20:30Z")
        self.assertEqual(vcs_readings.mark_time("2026-12-01T12:20:30.100+02:00"), "2026-12-01T10:20:30Z")
        self.assertEqual(vcs_readings.mark_time("2026-12-01T10:20:30Z"), "2026-12-01T10:20:30Z")
        # A text that is no instant stays as it is, and so does none.
        self.assertEqual(vcs_readings.mark_time("soon"), "soon")
        self.assertEqual(vcs_readings.mark_time(""), "")


if __name__ == "__main__":
    unittest.main()
