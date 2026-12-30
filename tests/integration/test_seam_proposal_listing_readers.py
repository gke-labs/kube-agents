"""Seam: the broker's kept listing of open proposals, and the scripts that read it.

`proposal_listing.ProposalListing.read()` writes the answer of the
`proposal-listing` verb. Three readers in other processes take it apart by field
names and a time format they declare for themselves: the session server's
incident pull request count (`_open_triage_pull_request_branches`), the
watcher's `listing_none` sweep (`github_scan_gate.sweep_listing_none`) and the
watcher's pull request sweep (`github_scan_gate.sweep_pr_comments`), which asks
only the repositories the listing shows an open proposal of the install's in. Each
has unit tests over a fixture written by hand, so a field renamed or a stamp
reformatted on the broker's side leaves every unit suite green while each
count comes back unknown and every automatic incident pull request is held.

Here the real listing answers both real readers. The fakes are at the ends:
the forge the listing refreshes from, and the sandbox hop between the reader
and the broker (`forge.call_install`), which is replaced by a direct call.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _seams import SCRIPTS_DIR

sys.path.insert(0, str(SCRIPTS_DIR))

# Before the session server is imported: it opens its database at import.
_DB_DIR = tempfile.TemporaryDirectory()
os.environ["SESSION_KV_DB_PATH"] = str(Path(_DB_DIR.name) / "session-kv.sqlite")

import forge  # noqa: E402
import github_scan_gate as gate  # noqa: E402
import session_kv_server  # noqa: E402
import vcs_broker  # noqa: E402
import proposal_listing  # noqa: E402
from proposal_listing import ProposalListing  # noqa: E402
from workspace_paths import WorkspaceError  # noqa: E402

HOST = "forge.example"
INSTALL = "kube-agents[bot]"
START = 1_800_000_000.0
REFRESH_SECONDS = 600
DAY_SECONDS = 86400
HOUR_SECONDS = 3600
HOP_TIMEOUT_SECONDS = 5.0
INCIDENT_BRANCH = "platform-agent/incident-7f3a"
OTHER_INCIDENT_BRANCH = "platform-agent/incident-9c1d"
THIRD_INCIDENT_BRANCH = "platform-agent/incident-2b6e"
# The layouts of one repository's URLs on a forge whose clone URL and page URL
# both differ from the name its rows carry (Bitbucket Data Center's do).
CLONE_LAYOUT = "scm"
PAGE_LAYOUT = ("projects", "repos")
BOARD_FILE = "kanban.db"
CARD_DONE = "done"
ADAPTER_PAGE_CAP_ROWS = 1000
NAMES = "abcdefg"
REPOSITORIES = [f"fake:{HOST}/acme/{name}" for name in NAMES]


def tearDownModule():
    _DB_DIR.cleanup()


class _Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


class _Forge:
    """Answers the open-proposal listing from memory, or refuses a repository."""

    name = "fake"
    hosts = (HOST,)

    def __init__(self):
        self.proposals: dict[str, list[dict]] = {}
        self.refused: set[str] = set()
        self.failing: set[str] = set()
        self.too_many: set[str] = set()

    def whoami(self, api):
        return None

    def proposal_list(self, api, repo, payload):
        if repo in self.refused:
            raise WorkspaceError("refused", status=404, code="FORGE_NOT_FOUND")
        if repo in self.failing:
            raise WorkspaceError("bad gateway", status=502, code="FORGE_UNAVAILABLE")
        if repo in self.too_many:
            # The adapter stopped at its own page cap: no page reaches the end of the list.
            return {"proposals": [], "count": 0, "truncated": True, "listCap": ADAPTER_PAGE_CAP_ROWS}
        page = self.proposals.get(repo, []) if payload["page"] == 1 else []
        return {"proposals": page, "count": len(page), "truncated": False}


class _Transport:
    def __init__(self):
        self.api = lambda *args, **kwargs: None

    def whoami(self):
        return INSTALL


class _Registry:
    def __init__(self, fake):
        self.fake = fake

    def resolve(self, locator):
        host, _, path = str(locator).partition("/")
        if host != HOST:
            raise WorkspaceError("no forge serves that host", status=501)
        return self.fake, self.parse(path)

    @staticmethod
    def parse(path):
        """The forge's own name for the repository, as a forge's `parse` gives it."""
        parts = path.split("/")
        if len(parts) == 3 and parts[0] == CLONE_LAYOUT:
            parts = parts[1:]
        elif len(parts) == 4 and (parts[0], parts[2]) == PAGE_LAYOUT:
            parts = [parts[1], parts[3]]
        return "/".join(parts)


def _proposal(number, source, repo="acme/a"):
    return {
        "number": number,
        "author": INSTALL,
        "source": source,
        "sourceRepo": repo,
        "labels": [],
        "updated": "2026-12-01T00:00:00Z",
        "title": "not kept",
        "state": "open",
    }


class ProposalListingReadersSeam(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        self.forge = _Forge()
        self.managed = list(REPOSITORIES)
        self.forge.proposals["acme/a"] = [_proposal(11, INCIDENT_BRANCH), _proposal(12, "agent/fix")]
        self.listing = ProposalListing(
            registry=_Registry(self.forge),
            transport_for=lambda fake, repo: _Transport(),
            managed_repositories=lambda: list(self.managed),
            budget=None,
            clock=self.clock,
            monotonic=self.clock,
        )
        self.payloads: list[tuple[str, dict]] = []
        hop = mock.patch.object(forge, "call_install", side_effect=self.broker)
        hop.start()
        self.addCleanup(hop.stop)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = mock.patch.dict(
            os.environ,
            {
                "HERMES_HOME": home.name,
                gate.INCIDENT_PR_OPT_IN_ENV: gate.INCIDENT_PR_OPT_IN_ON,
                gate.INCIDENT_PR_LIMIT_ENV: "5",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        # What a claim reads besides the listing: its reservations, the board, and the time.
        session_kv_server.init_db()
        with sqlite3.connect(session_kv_server.SESSION_KV_DB_PATH) as conn:
            conn.execute("DELETE FROM triage_pr_reservations")
        self.board = str(Path(home.name) / BOARD_FILE)
        with sqlite3.connect(self.board) as conn:
            conn.execute("CREATE TABLE tasks (id TEXT, session_id TEXT, assignee TEXT, title TEXT, status TEXT)")
            conn.execute("CREATE TABLE task_events (task_id TEXT, kind TEXT, payload TEXT, created_at REAL)")
        for patch in (
            mock.patch.object(session_kv_server, "KANBAN_DB_PATH", self.board),
            mock.patch.object(session_kv_server.time, "time", side_effect=self.clock),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def incident(self, name):
        """The session and the payload of one incident's triage."""
        payload = {"cluster": "c1", "namespace": "ns", "kind_of_object": "Deployment", "name": name, "reason": "CrashLoopBackOff"}
        return f"k8s-evt-{name}", payload

    def held(self, name, limit):
        """Whether the session server holds the automatic pull request of a new incident."""
        return session_kv_server._claim_triage_pull_request(*self.incident(name), limit) is not None

    def open_pull_request(self, name, number, repo):
        """The broker opens the incident's pull request and tells the listing, and the card finishes."""
        session_id, payload = self.incident(name)
        branch = session_kv_server._incident_branch(session_id, payload)
        self.listing.opened(self.forge, repo, _proposal(number, branch, repo))
        with sqlite3.connect(self.board) as conn:
            conn.execute(
                "INSERT INTO tasks VALUES (?,?,?,?,?)",
                (name, session_id, session_kv_server.INCIDENT_PR_ASSIGNEE, session_kv_server.TRIAGE_PR_CARD_TITLE_PREFIX + name, CARD_DONE),
            )
            conn.execute("INSERT INTO task_events VALUES (?,?,?,?)", (name, session_kv_server.PR_OPENED_EVENT_KIND, "{}", self.clock.now))

    def reserved(self):
        with sqlite3.connect(session_kv_server.SESSION_KV_DB_PATH) as conn:
            return conn.execute("SELECT COUNT(*) FROM triage_pr_reservations").fetchone()[0]

    def broker(self, verb, payload, **kwargs):
        """What the broker does with the verb: its own field name for the age, and the kept listing's answer."""
        self.payloads.append((verb, dict(payload)))
        self.assertEqual("proposal-listing", verb)
        return self.listing.read(max_age=payload.get(vcs_broker.PROPOSAL_LISTING_MAX_AGE_FIELD))

    def refresh(self, seconds=0):
        self.clock.now += seconds
        self.listing.run_pass()

    def count(self):
        return session_kv_server._open_triage_pull_request_branches(HOP_TIMEOUT_SECONDS)

    def asked_by_the_pull_request_sweep(self):
        """The managed repositories the watcher's pull request sweep asks the forge about, with the listing on."""
        provider = mock.Mock()
        provider.viewer_login.return_value = INSTALL
        provider.list_open_prs.return_value = []
        provider.truncations.return_value = []
        names = [key.partition(":")[2] for key in self.managed]
        with mock.patch("gitops_workspace.get_managed_repos", return_value=names), \
             mock.patch.object(forge, "provider_for", return_value=provider), \
             mock.patch.dict(os.environ, {gate.PR_LISTING_ENV: "on"}):
            result = gate.sweep_pr_comments()
        self.assertEqual(([], []), (result.cards, result.warnings))
        return [call.args[0] for call in provider.list_open_prs.call_args_list]

    def sweep(self):
        return gate.sweep_listing_none(now=datetime.fromtimestamp(self.clock.now, timezone.utc)).warnings

    # -- the session server's incident pull request count --

    def test_the_count_reads_the_incident_branches_and_the_read_time_of_a_real_listing(self):
        self.refresh()
        listing = self.count()
        self.assertIsNotNone(listing, "the session server could not read the broker's own answer")
        branches, listed_at = listing
        self.assertEqual({INCIDENT_BRANCH}, branches)
        self.assertEqual(START, listed_at)
        # The age the count sends is one the broker reads as an age.
        self.assertEqual(
            [("proposal-listing", {vcs_broker.PROPOSAL_LISTING_MAX_AGE_FIELD: session_kv_server.TRIAGE_PR_LISTING_MAX_AGE_S})],
            self.payloads,
        )

    # -- the watcher's pull request sweep --

    def test_the_pull_request_sweep_asks_only_the_repository_a_real_listing_shows_an_agent_proposal_in(self):
        # Before the first refresh nothing is listed, and the sweep asks every repository.
        self.assertEqual([f"{HOST}/acme/{name}" for name in NAMES], self.asked_by_the_pull_request_sweep())
        self.refresh()
        self.payloads.clear()
        self.assertEqual([f"{HOST}/acme/a"], self.asked_by_the_pull_request_sweep())
        # The age the sweep sends is one the broker reads as an age.
        self.assertEqual(
            [("proposal-listing", {vcs_broker.PROPOSAL_LISTING_MAX_AGE_FIELD: gate.PR_LISTING_MAX_AGE_S})],
            self.payloads,
        )
        # A listing older than the sweep accepts is not one it goes by.
        self.clock.now += gate.PR_LISTING_MAX_AGE_S + 1
        self.assertEqual([f"{HOST}/acme/{name}" for name in NAMES], self.asked_by_the_pull_request_sweep())

    def test_the_pull_request_sweep_does_not_take_a_fork_s_or_a_person_s_proposal_in_a_real_listing(self):
        self.forge.proposals["acme/a"] = [_proposal(11, "feat/human-work")]
        self.forge.proposals["acme/b"] = [_proposal(12, INCIDENT_BRANCH, repo="stranger/b")]
        self.forge.proposals["acme/c"] = [_proposal(13, INCIDENT_BRANCH, repo="acme/c")]
        self.refresh()
        self.assertEqual([f"{HOST}/acme/c"], self.asked_by_the_pull_request_sweep())

    def test_the_count_takes_a_repository_answered_none_and_refuses_one_answered_unknown(self):
        # Seven managed repositories: three may answer `none`.
        self.forge.refused = {"acme/e", "acme/f", "acme/g"}
        self.refresh()
        answer = self.listing.read()
        self.assertEqual((3, False), (len(answer["countedNone"]), answer["noneBoundExceeded"]))
        self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
        # A fourth passes the bound: each answers unknown, and so does the count.
        self.forge.refused.add("acme/d")
        self.refresh(REFRESH_SECONDS)
        self.assertTrue(self.listing.read()["noneBoundExceeded"])
        self.assertIsNone(self.count())

    def test_the_count_and_the_notice_go_by_the_path_the_broker_names_for_a_key_of_any_url_form(self):
        for form in ("projects/plat/repos/apps", "scm/plat/apps", "plat/apps"):
            with self.subTest(form=form):
                key = f"fake:{HOST}/{form}"
                self.managed = [key, *REPOSITORIES[1:]]
                self.forge.refused = set()
                self.forge.proposals["plat/apps"] = [
                    _proposal(31, INCIDENT_BRANCH, "PLAT/apps"),
                    _proposal(32, OTHER_INCIDENT_BRANCH, "stranger/apps"),
                    _proposal(33, THIRD_INCIDENT_BRANCH, ""),
                ]
                self.refresh(REFRESH_SECONDS)
                (answer,) = (item for item in self.listing.read()["repositories"] if item["repository"] == key)
                self.assertEqual(("listed", "plat/apps"), (answer["state"], answer["path"]))
                # The install's own pull request counts; the fork's and the one that names no repository do not.
                self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
                # The forge stops showing it: the notice names it as its rows do, not as it was registered.
                self.forge.refused = {"plat/apps"}
                self.refresh(REFRESH_SECONDS)
                self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
                self.refresh(DAY_SECONDS)
                (warning,) = self.sweep()
                self.assertTrue(warning.startswith("⚠️ **plat/apps:**"), warning)
                self.assertIn(f"and {HOST} now refuses to show it", warning)

    def test_the_count_refuses_a_real_listing_older_than_its_age(self):
        self.refresh()
        self.clock.now += session_kv_server.TRIAGE_PR_LISTING_MAX_AGE_S + 1
        self.assertIsNone(self.count())

    def test_the_age_past_which_the_broker_drops_a_failing_listing_is_the_age_the_count_accepts(self):
        # The broker cannot import the session server's constant: this holds its copy to it.
        self.assertEqual(session_kv_server.TRIAGE_PR_LISTING_MAX_AGE_S, proposal_listing.KEPT_LISTING_MAX_AGE_SECONDS)

    def test_a_listed_repository_that_fails_for_25_hours_counts_as_none_and_the_count_still_answers(self):
        self.refresh()
        self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
        self.forge.failing = {"acme/b"}
        # 24 hours of failed passes: its listing is as old as the count accepts, and still read.
        for _ in range(DAY_SECONDS // REFRESH_SECONDS):
            self.refresh(REFRESH_SECONDS)
        self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
        # On to 25 hours, counting between two passes and after each: the first count past the day ends the
        # listing, before the next pass fails, so no count is unknown.
        for _ in range(HOUR_SECONDS // REFRESH_SECONDS):
            self.clock.now += REFRESH_SECONDS // 2
            self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
            self.refresh(REFRESH_SECONDS - REFRESH_SECONDS // 2)
            self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
        answer = self.listing.read(max_age=session_kv_server.TRIAGE_PR_LISTING_MAX_AGE_S)
        b = REPOSITORIES[1]
        since = datetime.fromtimestamp(START + DAY_SECONDS + REFRESH_SECONDS // 2, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual([{"repository": b, "reason": "failed_refreshes", "since": since}], answer["countedNone"])
        self.assertEqual(
            {"repository": b, "path": "acme/b", "state": "none", "reason": "failed_refreshes", "since": since, "proposals": []},
            answer["repositories"][1],
        )
        # The notice comes once it has been counted so for a day, and once only.
        self.assertEqual([], self.sweep())
        self.refresh(DAY_SECONDS)
        (warning,) = self.sweep()
        self.assertTrue(warning.startswith("⚠️ **acme/b:**"), warning)
        self.assertIn(gate.LISTING_NONE_COUNTED, warning)
        self.assertEqual([], self.sweep())
        # A refresh that succeeds lists it again: off the list, the count still answers, the record is empty.
        self.forge.failing = set()
        self.refresh(REFRESH_SECONDS)
        self.assertEqual([], self.listing.read()["countedNone"])
        self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
        self.assertEqual([], self.sweep())
        self.assertEqual({}, gate._load_listing_notices())

    def test_incident_pull_requests_in_a_repository_the_forge_then_refuses_still_count(self):
        self.forge.proposals["acme/a"] = [_proposal(11, INCIDENT_BRANCH), _proposal(12, OTHER_INCIDENT_BRANCH)]
        self.refresh()
        self.assertTrue(self.held("web", 2))
        # The forge stops showing the repository; both pull requests are still open in it.
        self.forge.refused = {"acme/a"}
        self.refresh(REFRESH_SECONDS)
        self.assertEqual("none", self.listing.read()["repositories"][0]["state"])
        self.assertEqual({INCIDENT_BRANCH, OTHER_INCIDENT_BRANCH}, self.count().branches)
        self.assertTrue(self.held("web", 2))
        self.assertEqual(0, self.reserved())
        # The notice says what the count does.
        self.refresh(DAY_SECONDS)
        (warning,) = self.sweep()
        self.assertIn("Kage counts the pull requests of its own that it last saw there.", warning)
        # Listed again with one of them merged: the count follows the new listing.
        self.forge.refused = set()
        self.forge.proposals["acme/a"] = [_proposal(11, INCIDENT_BRANCH)]
        self.refresh(REFRESH_SECONDS)
        self.assertEqual({INCIDENT_BRANCH}, self.count().branches)
        self.assertFalse(self.held("web", 2))

    def test_a_pull_request_opened_into_a_failing_listing_still_counts_once_the_listing_ends(self):
        self.forge.proposals["acme/a"] = []
        self.refresh()
        self.forge.failing = {"acme/b"}
        for _ in range(23 * HOUR_SECONDS // REFRESH_SECONDS):
            self.refresh(REFRESH_SECONDS)
        self.assertFalse(self.held("db", 1))
        self.open_pull_request("db", 77, "acme/b")
        # The kept listing shows the pull request, so the reservation is released.
        self.assertTrue(self.held("other", 1))
        self.assertEqual(0, self.reserved())
        # Past 24 hours of failures the listing ends; the pull request is still open.
        for _ in range(2 * HOUR_SECONDS // REFRESH_SECONDS):
            self.refresh(REFRESH_SECONDS)
        b = self.listing.read(max_age=session_kv_server.TRIAGE_PR_LISTING_MAX_AGE_S)["repositories"][1]
        self.assertEqual(("none", [77]), (b["state"], [row["number"] for row in b["proposals"]]))
        self.assertTrue(self.held("other", 1))

    def test_a_listing_kept_through_failed_refreshes_does_not_hold_another_repository_s_settled_card(self):
        self.forge.proposals["acme/a"] = []
        self.refresh()
        self.forge.failing = {"acme/b"}
        for _ in range(HOUR_SECONDS // REFRESH_SECONDS):
            self.refresh(REFRESH_SECONDS)
        b = self.listing.read()["repositories"][1]
        self.assertEqual(("listed", HOUR_SECONDS // REFRESH_SECONDS), (b["state"], b["failures"]))
        # The read time the count goes by is the healthy repository's, not the failing one's.
        self.assertEqual(self.clock.now, self.count().oldest_read_at)
        self.assertFalse(self.held("web", 1))
        session_id, payload = self.incident("web")
        branch = session_kv_server._incident_branch(session_id, payload)
        # The pull request opens in the healthy repository, its card finishes, and it merges.
        self.clock.now += 60
        self.open_pull_request("web", 51, "acme/a")
        self.assertTrue(self.held("db", 1))
        self.forge.proposals["acme/a"] = []
        self.refresh(REFRESH_SECONDS)
        self.assertNotIn(branch, self.count().branches)
        self.assertFalse(self.held("db", 1), "the failing repository's old listing kept the settled card's reservation")

    def test_a_listing_kept_for_a_repository_with_too_many_open_does_not_hold_another_repository_s_settled_card(self):
        self.forge.proposals["acme/a"] = []
        self.refresh()
        # The repository grows past what a refresh reads: its rows are kept and no refresh replaces them.
        self.forge.too_many = {"acme/b"}
        for _ in range(HOUR_SECONDS // REFRESH_SECONDS):
            self.refresh(REFRESH_SECONDS)
        b = self.listing.read()["repositories"][1]
        self.assertEqual(("listed", "too_many_open", HOUR_SECONDS), (b["state"], b["reason"], b["age"]))
        self.assertNotIn("failures", b)
        # The read time the count goes by is the healthy repository's, not the kept one's.
        self.assertEqual(self.clock.now, self.count().oldest_read_at)
        self.assertFalse(self.held("web", 1))
        # The pull request opens in the healthy repository, its card finishes, and it merges before the next claim.
        self.clock.now += 60
        self.open_pull_request("web", 51, "acme/a")
        self.forge.proposals["acme/a"] = []
        self.refresh(REFRESH_SECONDS)
        self.assertEqual(set(), self.count().branches)
        self.assertFalse(self.held("db", 1), "the kept listing's old read time kept the settled card's reservation")
        self.assertEqual(1, self.reserved())

    def test_a_pull_request_the_listing_was_not_told_of_keeps_its_reservation_beside_a_failing_listing(self):
        self.forge.proposals["acme/a"] = []
        self.refresh()
        self.forge.failing = {"acme/b"}
        self.refresh(REFRESH_SECONDS)
        self.assertFalse(self.held("web", 1))
        session_id, payload = self.incident("web")
        branch = session_kv_server._incident_branch(session_id, payload)
        # The forge made the pull request in the healthy repository; the broker never got the answer.
        self.clock.now += 60
        with mock.patch.object(self.listing, "opened"):
            self.open_pull_request("web", 52, "acme/a")
        self.forge.proposals["acme/a"] = [_proposal(52, branch)]
        self.clock.now += 60
        self.assertTrue(self.held("db", 1))
        self.assertEqual(1, self.reserved())
        # The next refresh reads it, and the rows count it from then.
        self.refresh(REFRESH_SECONDS)
        self.assertTrue(self.held("db", 1))
        self.assertEqual(0, self.reserved())

    def test_a_pull_request_opened_in_a_repository_with_no_listing_still_counts_once_its_card_settles(self):
        self.forge.proposals["acme/a"] = []
        self.forge.refused = {"acme/b"}
        self.refresh()
        self.assertFalse(self.held("web", 2))
        self.assertFalse(self.held("api", 2))
        self.assertTrue(self.held("db", 2))
        # Both cards open their pull request in the repository the forge refuses to list, and finish.
        self.open_pull_request("web", 21, "acme/b")
        self.open_pull_request("api", 22, "acme/b")
        b = self.listing.read()["repositories"][1]
        self.assertEqual(("none", [21, 22]), (b["state"], [row["number"] for row in b["proposals"]]))
        # The listing is read again after they opened: nothing is reserved, and both still count.
        self.refresh(REFRESH_SECONDS)
        self.clock.now += 1
        self.assertTrue(self.held("db", 2))
        self.assertEqual(0, self.reserved())
        self.assertTrue(self.held("cache", 2))

    def test_a_listing_no_pass_refreshes_for_25_hours_leaves_the_count_unknown_and_posts_nothing(self):
        self.refresh()
        self.clock.now += DAY_SECONDS + HOUR_SECONDS
        answer = self.listing.read(max_age=session_kv_server.TRIAGE_PR_LISTING_MAX_AGE_S)
        self.assertEqual({("unknown", "too_old")}, {(item["state"], item["reason"]) for item in answer["repositories"]})
        self.assertEqual([], answer["countedNone"])
        self.assertIsNone(self.count())
        self.assertEqual([], self.sweep())

    # -- the watcher's listing_none sweep --

    def test_the_sweep_posts_a_real_counted_as_none_repository_after_a_day(self):
        self.forge.refused = {"acme/c"}
        self.refresh()
        self.assertEqual([], self.sweep())
        self.refresh(DAY_SECONDS)
        (warning,) = self.sweep()
        self.assertTrue(warning.startswith("⚠️ **acme/c:**"), warning)
        self.assertIn(gate.LISTING_NONE_COUNTED, warning)
        self.assertEqual([], self.sweep())

    def test_the_sweep_reads_a_real_listing_past_its_bound_as_a_hold(self):
        self.forge.refused = {"acme/d", "acme/e", "acme/f", "acme/g"}
        self.refresh()
        self.refresh(DAY_SECONDS)
        warnings = self.sweep()
        self.assertEqual(1 + len(self.forge.refused), len(warnings), warnings)
        self.assertIn(gate.LISTING_NONE_HELD, warnings[0])

    def test_the_sweep_forgets_a_repository_the_real_listing_lists_again(self):
        self.forge.refused = {"acme/c"}
        self.refresh()
        self.refresh(DAY_SECONDS)
        self.assertEqual(1, len(self.sweep()))
        self.forge.refused = set()
        self.refresh(REFRESH_SECONDS)
        self.assertEqual([], self.sweep())
        record = gate._load_listing_notices()
        self.assertEqual({}, record)


if __name__ == "__main__":
    unittest.main()
