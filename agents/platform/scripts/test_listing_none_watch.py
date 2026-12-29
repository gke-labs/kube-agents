#!/usr/bin/env python3
"""listing_none_watch.py, the listing_none sweep's helpers script row (#5622, I-1030).

The notice cases are github_scan_gate's ListingNoneSweepTest, run through the
script's one run: the broker's answer is the route's view (listed
repositories dropped), and the record is the run's state record in the
audit-report store, read back through `latest` on the next run.
"""

from __future__ import annotations

import http
import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "fleet-audit" / "scripts"))
import credential_proxy_client as client  # noqa: E402
import github_scan_gate as gate  # noqa: E402
import listing_none_watch as watch  # noqa: E402
import proposal_listing  # noqa: E402
import report_status  # noqa: E402
import vcs_broker  # noqa: E402
from test_sa_role_watch import FakeStore  # noqa: E402

STREAM = "listing-none-watch-canary"
REPO = "no_forge/local"
URL = "http://broker.invalid:8080"
HELD, HELD_AT = watch.LISTING_NONE_RECORD_HELD_KEY, watch.LISTING_NONE_RECORD_HELD_AT_KEY


def refusal(status: int, body: object) -> urllib.error.HTTPError:
    """The broker's refusal as urllib raises it, with a JSON body."""
    data = json.dumps(body).encode() if not isinstance(body, bytes) else body
    return urllib.error.HTTPError(URL + client.LISTING_NONE_WATCH_LISTING_ROUTE, status, "refused", {}, io.BytesIO(data))


class Harness(unittest.TestCase):
    """A run of the script against a fake broker answer and an in-memory store."""

    NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    # A store whose stream holds an earlier run's record (an empty one), so the
    # notice logic runs as the sweep's did; a first run takes a baseline instead.
    PRIOR_RUN = "task-0"

    def setUp(self):
        env = mock.patch.dict(os.environ, {
            watch.SCRIPT_MODE_ENV: "/var/run/task-token",
            watch.BROKER_URL_ENV: URL,
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.answer: object = {"repositories": [], "countedNone": []}
        self.reads: list[str] = []
        self.tasks = 0
        self.store = FakeStore()
        self.with_prior_run()
        for target, name, value in (
            (report_status, "BrokerReportStore", lambda url, log=None: self.store),
            (report_status, "task_trigger_stream", lambda: STREAM),
            (report_status, "task_id_from_credential", lambda: self.store.task),
            (watch, "publish_repo", lambda: REPO),
            (watch, "read_listing", self.read),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.clock = self.NOW
        clock = mock.patch.object(watch, "utc_now", side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def with_prior_run(self, record: dict | None = None):
        """A fresh store whose stream's last run left `record` (empty by default)."""
        self.store = FakeStore()
        self.store.task = self.PRIOR_RUN
        self.store.records["state-" + self.PRIOR_RUN] = watch.state_record(self.PRIOR_RUN, record or {})
        self.store.latest_by = self.store.stamp(STREAM)

    def read(self, url):
        self.reads.append(url)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def run_once(self, dry_run=False, now=None):
        """(exit code, stdout, stderr) of one run, as its own task."""
        self.tasks += 1
        self.store.task = f"task-{self.tasks}"
        self.clock = now or self.NOW
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {watch.PARAM_DRY_RUN_ENV: "true" if dry_run else "false"}):
            code = watch.run_script(out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def sweep(self, dry_run=False, now=None) -> list[str]:
        """The lines one good run says: none for [SILENT]."""
        code, out, err = self.run_once(dry_run=dry_run, now=now)
        self.assertEqual(0, code, err)
        return [] if out == watch.SILENT_MARKER + "\n" else out.rstrip("\n").split("\n")

    def record(self) -> dict | None:
        """The current record, as the next run reads it; None when no run published."""
        current = report_status.current_run_record(self.store, report_status.STATE_RECORD_PREFIX, STREAM, REPO)
        if current is None:
            return None
        doc = json.loads(current[1])
        self.assertEqual(watch.STATE_VERSION, doc.pop(watch.STATE_VERSION_KEY))
        self.assertEqual(current[0], doc.pop(watch.STATE_RUN_KEY))
        return doc


class ListingNoneNoticeTest(Harness):
    """github_scan_gate's ListingNoneSweepTest, through the row."""

    A = "fake:forge.example/acme/a"
    B = "github:github.com/acme/b"
    DAY_AGO = "2026-12-10T12:00:00Z"
    HELD_TEXT = (
        "Too many repositories are in that state for Kage to count them from what it last saw, so while an "
        "incident limit is set Kage opens no automatic incident pull requests."
    )
    NOW_HELD = (
        "⚠️ **Automatic incident pull requests are on hold:** too many repositories can't be listed for Kage to "
        "count them from what it last saw. An admin needs to check the repositories Kage reported earlier, or "
        "remove them from the `repositories` list. The credential broker's log names each one. The hold ends by itself once Kage "
        "can list them again."
    )
    TOLD_AT = "2026-12-11T12:00:00Z"

    def counted(self, key, since, reason="not_found", path=None):
        """`path` is the repository's own name on its forge, which the broker gives beside the key."""
        self.answer["countedNone"].append({"repository": key, "reason": reason, "since": since})
        entry = {"repository": key, "state": "none"}
        if path is not None:
            entry["path"] = path
        self.answer["repositories"].append(entry)

    def exceed(self, exceeded=True):
        """Put the broker past its bound, where each counted repository answers unknown, or back within it."""
        self.answer["noneBoundExceeded"] = exceeded
        counted = {item["repository"] for item in self.answer["countedNone"]}
        for item in self.answer["repositories"]:
            if item["repository"] in counted:
                item["state"] = "unknown" if exceeded else "none"

    # A key as `gitops_workspace._repository_keys` writes it, the path the
    # broker names for it (None: a broker that names none), and what the
    # notice calls the repository and its forge.
    NAMED = (
        # A forge host with no dot, registered as http://gitea:3000/acme/apps.
        ("gitea:gitea/acme/apps", "acme/apps", "acme/apps", "gitea"),
        ("gitea:gitea/acme/apps", None, "acme/apps", "gitea"),
        ("github:github.com/acme/b", "acme/b", "acme/b", "GitHub"),
        ("github:ghe.corp.example/acme/b", "acme/b", "acme/b", "ghe.corp.example"),
        ("gitlab:gitlab.com/group/sub/apps", "group/sub/apps", "group/sub/apps", "GitLab"),
        ("gitlab:gitlab.example/group/sub/apps", None, "group/sub/apps", "gitlab.example"),
        ("bitbucket-datacenter:bb.example/projects/plat/repos/apps", "plat/apps", "plat/apps", "bb.example"),
        ("bitbucket-datacenter:bb.example/scm/plat/tools", "plat/tools", "plat/tools", "bb.example"),
        # A broker that names no path: the key's own path, whole.
        ("bitbucket-datacenter:bb.example/scm/plat/tools", None, "scm/plat/tools", "bb.example"),
        # A path the broker names that is not text is not used.
        ("gitea:gitea.example/acme/apps", 7, "acme/apps", "gitea.example"),
        ("gitea:gitea.example/acme/apps", "", "acme/apps", "gitea.example"),
    )

    def test_the_keys_named_here_are_the_ones_the_managed_list_is_keyed_by(self):
        import gitops_workspace

        for url, kind, key in (
            ("http://gitea:3000/acme/apps", "gitea", "gitea:gitea/acme/apps"),
            ("https://github.com/acme/b", "github", "github:github.com/acme/b"),
            ("https://gitlab.com/group/sub/apps", "gitlab", "gitlab:gitlab.com/group/sub/apps"),
            ("https://bb.example/scm/plat/tools.git", "bitbucket-datacenter", "bitbucket-datacenter:bb.example/scm/plat/tools"),
        ):
            with self.subTest(url=url), mock.patch.object(gitops_workspace, "github_host", return_value="github.com"):
                self.assertEqual([key], gitops_workspace._repository_keys([{"url": url, "type": kind}], "managed_repos"))

    def test_a_repository_is_named_as_the_sweep_names_it(self):
        for key, path, name, forge_name in self.NAMED:
            with self.subTest(key=key, path=path):
                self.assertEqual((name, forge_name), watch.listing_named(key, path))
                self.assertEqual(gate._listing_named(key, path), watch.listing_named(key, path))

    def test_one_repository_is_named_by_the_path_the_broker_gives_and_its_forge_by_the_key_s_host(self):
        for key, path, name, forge_name in self.NAMED:
            for reason, line in (
                (
                    "not_found",
                    f"⚠️ **{name}:** Kage hasn't been able to list this repository for a day, and {forge_name} now "
                    "refuses to show it: it is gone, renamed, or hidden from Kage's credentials. Kage counts the "
                    "pull requests of its own that it last saw there. An admin needs to fix the repository's name or its "
                    "access, or remove it from the `repositories` list.",
                ),
                (
                    "failed_refreshes",
                    f"⚠️ **{name}:** Kage hasn't been able to list this repository on {forge_name} for a day. Kage counts "
                    "the pull requests of its own that it last saw there. An admin needs to check the repository, or remove it "
                    "from the `repositories` list.",
                ),
            ):
                with self.subTest(key=key, path=path, reason=reason):
                    self.with_prior_run()
                    self.answer = {"repositories": [], "countedNone": []}
                    self.counted(key, self.DAY_AGO, reason=reason, path=path)
                    self.assertEqual([line], self.sweep())

    def test_each_row_of_a_post_of_several_names_its_repository_and_forge_the_same_way(self):
        named = [self.NAMED[index] for index in (0, 2, 3, 4, 6)]
        self.assertEqual(watch.LISTING_NONE_NOTICE_MAX_NAMED, len(named))
        for number, (key, path, _name, _forge) in enumerate(named):
            self.counted(key, self.DAY_AGO, reason="not_found" if number % 2 else "failed_refreshes", path=path)
        self.assertEqual(
            [
                "• **acme/apps** on gitea",
                "• **acme/b** on GitHub, which now refuses to show it: it is gone, renamed, or hidden from Kage's "
                "credentials",
                "• **acme/b** on ghe.corp.example",
                "• **group/sub/apps** on GitLab, which now refuses to show it: it is gone, renamed, or hidden from "
                "Kage's credentials",
                "• **plat/apps** on bb.example",
            ],
            self.sweep()[1:],
        )

    def test_it_reads_the_listing_route_once_a_run(self):
        self.assertEqual([], self.sweep())
        self.assertEqual([URL], self.reads)

    def test_the_incident_settings_are_the_operators_to_read_not_the_scripts(self):
        # The operator renders the row only where the incident count reads the
        # listing; the worker's cleared environment carries neither setting.
        self.counted(self.A, self.DAY_AGO)
        with mock.patch.dict(os.environ, {
            gate.INCIDENT_PR_OPT_IN_ENV: "false", gate.INCIDENT_PR_LIMIT_ENV: "0",
        }):
            self.assertEqual(1, len(self.sweep()))
        source = Path(watch.__file__).read_text(encoding="utf-8")
        code = source.split('"""', 2)[2]
        self.assertNotIn(gate.INCIDENT_PR_OPT_IN_ENV, code)
        self.assertNotIn(gate.INCIDENT_PR_LIMIT_ENV, code)

    def test_a_repository_counted_for_less_than_a_day_posts_nothing(self):
        self.counted(self.A, "2026-12-10T12:00:01Z")
        self.assertEqual([], self.sweep())
        self.assertEqual({}, self.record())

    def test_one_repository_counted_for_a_day_gets_one_line_that_names_it(self):
        for key, reason, line in (
            (
                self.A,
                "not_found",
                "⚠️ **acme/a:** Kage hasn't been able to list this repository for a day, and forge.example now "
                "refuses to show it: it is gone, renamed, or hidden from Kage's credentials. Kage counts the "
                "pull requests of its own that it last saw there. An admin needs to fix the repository's name or its "
                "access, or remove it from the `repositories` list.",
            ),
            (
                self.B,
                "failed_refreshes",
                "⚠️ **acme/b:** Kage hasn't been able to list this repository on GitHub for a day. Kage counts "
                "the pull requests of its own that it last saw there. An admin needs to check the repository, or remove it "
                "from the `repositories` list.",
            ),
        ):
            with self.subTest(reason=reason):
                self.with_prior_run()
                self.answer = {"repositories": [], "countedNone": []}
                self.counted(key, self.DAY_AGO, reason=reason)
                self.assertEqual([line], self.sweep())
                # Not one for each run.
                self.assertEqual([], self.sweep())
                self.assertEqual({key: self.DAY_AGO}, self.record())

    def test_several_repositories_in_one_post_say_the_effect_and_the_fix_once(self):
        self.counted(self.A, self.DAY_AGO)
        self.counted(self.B, "2026-12-09T00:00:00Z", reason="failed_refreshes")
        warnings = self.sweep()
        self.assertEqual(
            [
                "⚠️ **Kage hasn't been able to list 2 repositories for a day.** Kage counts the pull requests of "
                "its own that it last saw in each. An admin needs to check each repository's name and access, or "
                "remove it from the `repositories` list.",
                "• **acme/a** on forge.example, which now refuses to show it: it is gone, renamed, or hidden from "
                "Kage's credentials",
                "• **acme/b** on GitHub",
            ],
            warnings,
        )
        post = "\n".join(warnings)
        self.assertEqual(1, post.count("Kage counts the pull requests"))
        self.assertEqual(1, post.count("An admin needs"))
        self.assertEqual([], self.sweep())
        self.assertEqual({self.A: self.DAY_AGO, self.B: "2026-12-09T00:00:00Z"}, self.record())

    def test_a_broker_restart_does_not_post_the_notice_again(self):
        self.counted(self.A, self.DAY_AGO)
        self.assertEqual(1, len(self.sweep()))
        # After a restart the broker's list is empty until the repository is refused again, with a new time.
        self.answer = {"repositories": [{"repository": self.A, "state": "unknown"}], "countedNone": []}
        self.assertEqual([], self.sweep())
        self.answer = {"repositories": [], "countedNone": []}
        self.counted(self.A, "2026-12-11T11:00:00Z")
        later = datetime(2026, 12, 13, tzinfo=timezone.utc)
        self.assertEqual([], self.sweep(now=later))

    def test_a_repository_listed_again_or_no_longer_managed_can_be_posted_again(self):
        # The view drops a listed repository whole, so listed again and no
        # longer managed both read as its absence.
        self.counted(self.A, self.DAY_AGO)
        self.sweep()
        self.answer = {"repositories": [], "countedNone": []}
        self.sweep()
        self.assertEqual({}, self.record())
        self.counted(self.A, "2026-12-12T00:00:00Z")
        later = datetime(2026, 12, 13, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(1, len(self.sweep(now=later)))

    def test_an_install_whose_bound_is_none_at_all_is_not_told_of_too_many_repositories(self):
        """One or two managed repositories: the broker's bound is 0, so one unlistable repository is past it."""
        self.counted(self.A, self.DAY_AGO)
        self.answer["noneBound"] = 0
        self.exceed()
        (warning,) = self.sweep()
        self.assertEqual(
            "⚠️ **acme/a:** Kage hasn't been able to list this repository for a day, and forge.example now refuses "
            "to show it: it is gone, renamed, or hidden from Kage's credentials. With this few repositories Kage "
            "does not count one it can't list from what it last saw, so while an incident limit is set Kage opens "
            "no automatic incident pull requests. An admin needs to fix the repository's name or its access, or "
            "remove it from the `repositories` list.",
            warning,
        )
        self.assertNotIn("Too many", warning)
        # Both of a two-repository install: the post of several says the same.
        self.with_prior_run()
        self.answer = {"repositories": [], "countedNone": [], "noneBound": 0}
        self.counted(self.A, self.DAY_AGO)
        self.counted(self.B, self.DAY_AGO)
        self.exceed()
        first = self.sweep()[0]
        self.assertIn("With this few repositories Kage does not count one it can't list", first)
        self.assertNotIn("Too many", first)
        # A bound the answer does not give as a number keeps the usual sentence.
        for bound in (None, False, "0"):
            with self.subTest(bound=bound):
                self.with_prior_run()
                self.answer = {"repositories": [], "countedNone": [], "noneBound": bound}
                self.counted(self.A, self.DAY_AGO)
                self.exceed()
                self.assertIn(self.HELD_TEXT, self.sweep()[0])

    def test_past_the_brokers_bound_the_notice_says_incident_pull_requests_are_held(self):
        self.counted(self.A, self.DAY_AGO)
        # Counted for under a day: past the bound of 1 with it, and not yet posted about.
        self.counted(self.B, "2026-12-11T11:00:00Z", reason="failed_refreshes")
        self.answer["noneBound"] = 1
        self.exceed()
        (warning,) = self.sweep()
        self.assertEqual(
            "⚠️ **acme/a:** Kage hasn't been able to list this repository for a day, and forge.example now refuses "
            f"to show it: it is gone, renamed, or hidden from Kage's credentials. {self.HELD_TEXT} An admin "
            "needs to fix the repository's name or its access, or remove it from the `repositories` list.",
            warning,
        )
        self.assertNotIn("Kage counts the pull requests of its own", warning)
        self.assertEqual([], self.sweep())
        self.assertEqual({self.A: self.DAY_AGO, HELD: "true", HELD_AT: self.TOLD_AT}, self.record())

    def test_crossing_the_bound_after_the_notices_posts_once_that_pull_requests_are_on_hold(self):
        keys = [f"github:github.com/acme/r{index}" for index in range(4)]
        for key in keys:
            self.counted(key, self.DAY_AGO)
        self.assertEqual(5, len(self.sweep()))
        self.assertNotIn(HELD, self.record())
        self.exceed()
        self.assertEqual([self.NOW_HELD], self.sweep())
        # Once for the crossing, and the next run reads the record.
        self.assertEqual([], self.sweep())
        self.assertEqual("true", self.record()[HELD])
        self.assertEqual(self.TOLD_AT, self.record()[HELD_AT])

    def test_a_crossing_on_an_install_whose_bound_is_none_at_all_does_not_say_too_many(self):
        self.counted(self.A, self.DAY_AGO)
        self.answer["noneBound"] = 1
        self.assertEqual(1, len(self.sweep()))
        self.answer["noneBound"] = 0
        self.exceed()
        self.assertEqual(
            [
                "⚠️ **Automatic incident pull requests are on hold:** with this few repositories Kage does not "
                "count one it can't list from what it last saw. An admin needs to check the repositories Kage "
                "reported earlier, or remove them from the `repositories` list. The credential broker's log names "
                "each one. The hold ends by itself once Kage can list them again."
            ],
            self.sweep(),
        )
        self.assertEqual([], self.sweep())

    def test_a_dry_run_of_a_crossing_reports_it_and_records_nothing(self):
        self.counted(self.A, self.DAY_AGO)
        self.sweep()
        before, writes = self.record(), list(self.store.writes)
        self.exceed()
        lines = self.sweep(dry_run=True)
        self.assertEqual([self.NOW_HELD, watch.DRY_RUN_EMPTY_RECORD_HEADER], lines[:2])
        # From an empty record the same answer is a fresh notice that says the hold itself.
        (empty,) = lines[2:]
        self.assertIn(self.HELD_TEXT, empty)
        self.assertEqual(before, self.record())
        self.assertEqual(writes, self.store.writes)

    def test_the_end_of_a_hold_posts_nothing_and_clears_the_mark(self):
        self.counted(self.A, self.DAY_AGO)
        self.exceed()
        self.assertEqual(1, len(self.sweep()))
        self.exceed(False)
        self.assertEqual([], self.sweep())
        self.assertEqual({self.A: self.DAY_AGO, HELD_AT: self.TOLD_AT}, self.record())

    def test_a_bound_crossed_again_within_a_day_does_not_post_the_hold_again(self):
        keys = [f"github:github.com/acme/r{index}" for index in range(4)]
        for key in keys:
            self.counted(key, self.DAY_AGO)
        self.sweep()
        self.exceed()
        self.assertEqual([self.NOW_HELD], self.sweep())
        for minutes in range(10, 24 * 60, 10):
            self.exceed(minutes % 20 == 0)
            self.assertEqual([], self.sweep(now=self.NOW + timedelta(minutes=minutes)), minutes)
        # A day after chat was told, a crossing is posted again, once.
        self.exceed(False)
        self.sweep(now=self.NOW + timedelta(days=1))
        self.assertNotIn(HELD_AT, self.record())
        self.exceed()
        self.assertEqual([self.NOW_HELD], self.sweep(now=self.NOW + timedelta(days=1, minutes=10)))
        self.assertEqual([], self.sweep(now=self.NOW + timedelta(days=1, minutes=20)))

    def test_a_hold_that_starts_within_a_day_of_the_last_and_stays_is_posted_once_the_day_is_up(self):
        keys = [f"github:github.com/acme/r{index}" for index in range(4)]
        for key in keys:
            self.counted(key, self.DAY_AGO)
        self.sweep()
        noticed = dict.fromkeys(keys, self.DAY_AGO)
        self.exceed()
        self.assertEqual([self.NOW_HELD], self.sweep())
        self.assertEqual({**noticed, HELD: "true", HELD_AT: self.TOLD_AT}, self.record())
        self.exceed(False)
        self.assertEqual([], self.sweep(now=self.NOW + timedelta(minutes=10)))
        self.assertEqual({**noticed, HELD_AT: self.TOLD_AT}, self.record())
        self.exceed()
        for minutes in range(20, 24 * 60, 10):
            self.assertEqual([], self.sweep(now=self.NOW + timedelta(minutes=minutes)), minutes)
            self.assertEqual({**noticed, HELD_AT: self.TOLD_AT}, self.record(), minutes)
        self.assertEqual([self.NOW_HELD], self.sweep(now=self.NOW + timedelta(days=1)))
        self.assertEqual({**noticed, HELD: "true", HELD_AT: "2026-12-12T12:00:00Z"}, self.record())
        for minutes in range(10, 24 * 60, 10):
            self.assertEqual([], self.sweep(now=self.NOW + timedelta(days=1, minutes=minutes)), minutes)
        self.assertEqual({**noticed, HELD: "true", HELD_AT: "2026-12-12T12:00:00Z"}, self.record())
        self.assertEqual([], self.sweep(now=self.NOW + timedelta(days=2)))
        self.assertEqual({**noticed, HELD: "true"}, self.record())

    def test_a_hold_that_lasts_is_posted_once_however_long_it_lasts(self):
        keys = [f"github:github.com/acme/r{index}" for index in range(4)]
        for key in keys:
            self.counted(key, self.DAY_AGO)
        self.sweep()
        self.exceed()
        self.assertEqual([self.NOW_HELD], self.sweep())
        for days in (1, 2, 7):
            self.assertEqual([], self.sweep(now=self.NOW + timedelta(days=days)), days)

    def test_a_hold_is_not_over_while_any_repository_still_answers_unknown(self):
        self.counted(self.A, self.DAY_AGO)
        self.exceed()
        self.sweep()
        self.answer = {
            "repositories": [{"repository": self.A, "state": "unknown"}],
            "countedNone": [],
            "noneBoundExceeded": False,
        }
        self.assertEqual([], self.sweep())
        self.assertEqual("true", self.record()[HELD])
        # The repositories all listed again (out of the view) ends it, with nothing posted.
        self.answer = {"repositories": [], "countedNone": []}
        self.assertEqual([], self.sweep())
        self.assertEqual({HELD_AT: self.TOLD_AT}, self.record())

    def test_past_the_bound_with_nothing_noticed_yet_posts_nothing_until_the_day_is_up(self):
        self.counted(self.A, "2026-12-11T11:00:00Z")
        self.exceed()
        self.assertEqual([], self.sweep())
        self.assertEqual({}, self.record())

    def test_a_tick_names_a_few_repositories_and_counts_the_rest(self):
        for bound_exceeded, effect in (
            (False, "Kage counts the pull requests of its own that it last saw in each."),
            (True, self.HELD_TEXT),
        ):
            with self.subTest(exceeded=bound_exceeded):
                self.with_prior_run()
                self.answer = {"repositories": [], "countedNone": [], "noneBoundExceeded": bound_exceeded}
                keys = [f"github:github.com/acme/r{index:03d}" for index in range(800)]
                for key in keys:
                    self.counted(key, self.DAY_AGO)
                warnings = self.sweep()
                self.assertEqual(watch.LISTING_NONE_NOTICE_MAX_NAMED + 2, len(warnings))
                self.assertEqual(
                    f"⚠️ **Kage hasn't been able to list 800 repositories for a day.** {effect} An admin needs to "
                    "check each repository's name and access, or remove it from the `repositories` list.",
                    warnings[0],
                )
                self.assertTrue(warnings[1].startswith("• **acme/r000** on GitHub"), warnings[1])
                self.assertEqual("• 795 more: the credential broker's log names each one", warnings[-1])
                post = "\n".join(warnings)
                self.assertEqual(1, post.count(effect))
                self.assertEqual(1, post.count("An admin needs"))
                self.assertNotIn("credential proxy", post)
                self.assertEqual(set(keys), set(self.record()) - {HELD, HELD_AT})
                self.assertEqual([], self.sweep())

    def test_one_repository_past_the_named_few_is_counted_in_the_singular(self):
        for index in range(watch.LISTING_NONE_NOTICE_MAX_NAMED + 1):
            self.counted(f"github:github.com/acme/r{index}", self.DAY_AGO)
        self.assertEqual("• 1 more: the credential broker's log names it", self.sweep()[-1])

    def test_a_dry_run_reports_and_writes_no_record(self):
        self.counted(self.A, self.DAY_AGO)
        notice, header, empty = self.sweep(dry_run=True)
        self.assertIn("**acme/a:**", notice)
        self.assertEqual((watch.DRY_RUN_EMPTY_RECORD_HEADER, notice), (header, empty))
        self.assertEqual([], self.store.writes)
        self.assertEqual({}, self.record())

    def test_a_dry_run_says_what_a_run_from_an_empty_record_would_post(self):
        # Parity evidence against the sweep: whatever this stream's record
        # holds, a dry run also prints, labelled, what the sweep would post
        # from no record at all.
        self.with_prior_run({self.A: self.DAY_AGO})
        self.counted(self.A, self.DAY_AGO)
        self.counted(self.B, self.DAY_AGO, reason="failed_refreshes")
        lines = self.sweep(dry_run=True)
        i = lines.index(watch.DRY_RUN_EMPTY_RECORD_HEADER)
        self.assertIn("**acme/b:**", lines[0])
        self.assertEqual(1, i, lines)
        empty = lines[i + 1:]
        self.assertEqual(watch.decide(self.answer, {}, self.NOW).lines, empty)
        self.assertTrue(empty[0].startswith("⚠️ **Kage hasn't been able to list 2 repositories for a day.**"), empty)
        self.assertEqual([], self.store.writes)
        # With nothing to say either way, the dry run is silent.
        self.with_prior_run({self.A: self.DAY_AGO})
        self.answer = {"repositories": [{"repository": self.A, "state": "none"}],
                       "countedNone": [{"repository": self.A, "reason": "x", "since": "2026-12-11T11:00:00Z"}]}
        self.assertEqual([], self.sweep(dry_run=True))
        # A first run whose one repository is baselined: the empty record would post it.
        self.store = FakeStore()
        self.answer = {"repositories": [{"repository": self.A, "state": "none"}],
                       "countedNone": [{"repository": self.A, "reason": "x", "since": "2026-12-01T00:00:00Z"}]}
        self.assertEqual([watch.BASELINE_DRY_RUN_TOLD.format(count=1), watch.DRY_RUN_EMPTY_RECORD_HEADER], self.sweep(dry_run=True)[:2])

    def test_a_record_write_that_fails_says_nothing_and_the_next_run_says_it(self):
        self.counted(self.A, self.DAY_AGO)
        self.assertEqual(1, len(self.sweep()))
        earlier = self.record()
        self.counted(self.B, self.DAY_AGO)

        def unavailable(*args, **kwargs):
            raise report_status.ReportStoreUnavailable("the report store is unavailable: HTTP 503", 503)

        for name in ("write_run_record", "write_run", "write_latest"):
            with self.subTest(failed=name), mock.patch.object(self.store, name, unavailable):
                code, out, err = self.run_once()
                self.assertEqual((1, ""), (code, out))
                self.assertIn("the run state could not be written", err)
                self.assertEqual(earlier, self.record())
        (warning,) = self.sweep()
        self.assertIn("**acme/b:**", warning)
        self.assertEqual({self.A: self.DAY_AGO, self.B: self.DAY_AGO}, self.record())

    def test_an_answer_that_is_not_the_views_shape_fails_the_run(self):
        # The sweep stayed quiet on this; a row has a run to fail, and fails it.
        for answer in ({"repositories": "nope"}, {"countedNone": []}, [], None):
            with self.subTest(answer=answer):
                self.answer = answer
                code, out, err = self.run_once()
                self.assertEqual((1, ""), (code, out))
                self.assertIn("could not be read", err)
        self.assertEqual([], self.store.writes)

    def test_an_entry_without_a_readable_time_or_name_is_skipped(self):
        self.counted(self.A, "yesterday")
        self.counted("", "2026-12-01T00:00:00Z")
        self.assertEqual([], self.sweep())

    def test_a_date_reads_as_its_midnight_as_the_sweep_reads_it(self):
        for raw in ("2026-12-10", "2026-12-10T12:00:00Z", "2026-12-10T12:00:00", "2026-12-10T13:00:00+01:00", "yesterday", "", None, 7):
            with self.subTest(raw=raw):
                self.assertEqual(gate._parse_any_timestamp(raw), watch.parse_time(raw))

    def test_a_time_whose_shift_to_utc_leaves_the_calendar_is_skipped_as_unreadable(self):
        for raw in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
            with self.subTest(raw=raw):
                self.assertIsNone(watch.parse_time(raw))
        self.counted(self.A, "0001-01-01T00:00:00+01:00")
        self.counted(self.B, self.DAY_AGO)
        (line,) = self.sweep()
        self.assertIn("**acme/b:**", line)
        self.assertEqual({self.B: self.DAY_AGO}, self.record())


class FirstRunBaselineTest(Harness):
    """A stream with no state record and no seed: a baseline, not a burst of old notices."""

    OLD = "2026-12-10T10:59:59Z"  # one day, one hour and a second ago: past the margin
    EDGE = "2026-12-10T11:00:00Z"  # one day and one hour ago exactly: the margin's own edge
    NEW = "2026-12-10T11:30:00Z"  # past a day, inside the margin

    def setUp(self):
        super().setUp()
        self.store = FakeStore()

    def counted(self, key, since, state="none"):
        self.answer["countedNone"].append({"repository": key, "reason": "not_found", "since": since})
        self.answer["repositories"].append({"repository": key, "state": state})

    def test_a_run_with_no_prior_state_records_the_old_entries_and_posts_nothing(self):
        self.counted("github:github.com/acme/old", self.OLD)
        self.counted("github:github.com/acme/edge", self.EDGE)
        code, out, err = self.run_once()
        self.assertEqual((0, "[SILENT]\n"), (code, out))
        self.assertEqual({"github:github.com/acme/old": self.OLD, "github:github.com/acme/edge": self.EDGE}, self.record())
        self.assertIn("first run: recorded 2 repositories and no hold as already told", err)

    def test_a_second_run_does_not_baseline_again(self):
        self.counted("github:github.com/acme/old", self.OLD)
        self.assertEqual([], self.sweep())
        # A repository first counted just now is past the margin a day and more later:
        # the run after the first notices it.
        self.counted("github:github.com/acme/later", "2026-12-11T12:00:00Z")
        later = self.NOW + watch.LISTING_NONE_NOTICE_AFTER + watch.BASELINE_MARGIN + timedelta(hours=1)
        (line,) = self.sweep(now=later)
        self.assertIn("**acme/later:**", line)
        self.assertEqual({"github:github.com/acme/old", "github:github.com/acme/later"}, set(self.record()))

    def test_old_and_new_entries_split_at_the_margin(self):
        self.assertEqual(timedelta(hours=1), watch.BASELINE_MARGIN)
        self.counted("github:github.com/acme/old", self.OLD)
        self.counted("github:github.com/acme/new", self.NEW)
        self.counted("github:github.com/acme/young", "2026-12-10T12:00:01Z")
        (line,) = self.sweep()
        self.assertIn("**acme/new:**", line)
        self.assertNotIn("acme/old", line)
        self.assertEqual({"github:github.com/acme/old": self.OLD, "github:github.com/acme/new": self.NEW}, self.record())
        # Neither is said again.
        self.assertEqual([], self.sweep())

    def test_a_first_run_past_the_bound_records_the_hold_and_posts_nothing(self):
        self.counted("github:github.com/acme/old", self.OLD, state="unknown")
        self.answer["noneBoundExceeded"] = True
        code, out, err = self.run_once()
        self.assertEqual((0, "[SILENT]\n"), (code, out))
        self.assertEqual({"github:github.com/acme/old": self.OLD, HELD: "true", HELD_AT: "2026-12-11T12:00:00Z"}, self.record())
        self.assertIn("the crossed bound", err)
        # The hold is not posted later in the day either.
        self.assertEqual([], self.sweep(now=self.NOW + timedelta(hours=1)))
        # With nothing old to record, a crossed bound is still recorded as told.
        self.store = FakeStore()
        self.answer = {"repositories": [], "countedNone": [], "noneBoundExceeded": True}
        self.counted("github:github.com/acme/young", "2026-12-11T11:00:00Z", state="unknown")
        self.assertEqual([], self.sweep())
        self.assertEqual({HELD: "true", HELD_AT: "2026-12-11T12:00:00Z"}, self.record())

    def test_a_first_run_past_the_bound_with_a_new_entry_says_the_hold_in_its_notice(self):
        self.counted("github:github.com/acme/old", self.OLD, state="unknown")
        self.counted("github:github.com/acme/new", self.NEW, state="unknown")
        self.answer["noneBoundExceeded"] = True
        (line,) = self.sweep()
        self.assertIn("**acme/new:**", line)
        self.assertIn(watch.LISTING_NONE_HELD, line)

    def test_a_dry_first_run_writes_nothing_and_says_what_it_would_record(self):
        self.counted("github:github.com/acme/old", self.OLD, state="unknown")
        self.counted("github:github.com/acme/new", self.NEW, state="unknown")
        self.answer["noneBoundExceeded"] = True
        lines = self.sweep(dry_run=True)
        self.assertEqual(7, len(lines), lines)
        self.assertIn("**acme/new:**", lines[0])
        self.assertEqual(watch.BASELINE_DRY_RUN_TOLD.format(count=1), lines[1])
        self.assertEqual(watch.BASELINE_DRY_RUN_HELD, lines[2])
        # From an empty record both are posted, in one post that says the hold.
        self.assertEqual(watch.DRY_RUN_EMPTY_RECORD_HEADER, lines[3])
        self.assertIn("list 2 repositories", lines[4])
        self.assertEqual(["• **acme/old**", "• **acme/new**"], [line.split(" on ")[0] for line in lines[5:]])
        self.assertEqual([], self.store.writes)
        self.assertIsNone(self.record())

    def test_an_existing_state_record_is_the_prior_state_and_what_it_told_is_not_said_again(self):
        old = "github:github.com/acme/old"
        self.counted(old, self.OLD)
        self.counted("github:github.com/acme/new", self.NEW)
        for name, prior in (
            ("a run's record", lambda: self.with_prior_run({old: self.OLD})),
            ("the seed", lambda: self.store.records.__setitem__("state-seed", watch.state_record("seed", {old: self.OLD}))),
        ):
            with self.subTest(prior=name):
                self.store = FakeStore()
                prior()
                (line,) = self.sweep()
                self.assertIn("**acme/new:**", line)
                self.assertNotIn("acme/old", line)
                self.assertEqual({old, "github:github.com/acme/new"}, set(self.record()))
        # An empty prior record is a prior state too: the old repository was not told, so it is.
        self.with_prior_run({})
        lines = self.sweep()
        self.assertIn("list 2 repositories", lines[0])


class ScriptModeTest(Harness):
    def test_a_quiet_run_claims_the_run_then_publishes_it(self):
        code, out, _ = self.run_once()
        self.assertEqual((0, "[SILENT]\n"), (code, out))
        self.assertEqual(["record", "run", "latest"], [w[0] for w in self.store.writes[-3:]])
        self.assertEqual(("record", STREAM, REPO, "state-task-1"), self.store.writes[0])
        doc = json.loads(self.store.records["state-task-1"])
        self.assertEqual({"version": watch.STATE_VERSION, "run_id": "task-1"}, doc)
        envelope = json.loads(self.store.latest)
        self.assertEqual(
            {"audit_id": STREAM, "repo": REPO, "run_id": "task-1", "outcome": "ok", "silent_ok": True, "partial": False},
            {k: envelope[k] for k in ("audit_id", "repo", "run_id", "outcome", "silent_ok", "partial")},
        )
        self.assertEqual([self.NOW.strftime(report_status.RUN_STAMP_FORMAT) + ".json"], list(self.store.ring))
        self.assertRegex(next(iter(self.store.ring)), report_status.RUN_NAME_RE)

    def test_a_run_that_says_something_is_not_silent_in_the_store(self):
        self.answer = {"repositories": [{"repository": "github:github.com/acme/a", "state": "none"}],
                       "countedNone": [{"repository": "github:github.com/acme/a", "reason": "x", "since": "2026-12-10T12:00:00Z"}]}
        self.assertEqual(1, len(self.sweep()))
        self.assertFalse(json.loads(self.store.latest)["silent_ok"])

    def test_a_retried_run_whose_record_differs_says_nothing(self):
        self.answer = {"repositories": [{"repository": "github:github.com/acme/a", "state": "none"}],
                       "countedNone": [{"repository": "github:github.com/acme/a", "reason": "x", "since": "2026-12-10T12:00:00Z"}]}
        self.store.records["state-task-1"] = b'{"run_id":"task-1","version":1}\n'
        writes = len(self.store.writes)
        code, out, _ = self.run_once()
        self.assertEqual((0, "[SILENT]\n"), (code, out))
        self.assertEqual(["record"], [w[0] for w in self.store.writes[writes:]])

    def test_the_dry_run_parameter(self):
        for value, dry in (("true", True), ("1", True), ("YES", True), ("", False), ("false", False), ("0", False), ("no", False)):
            with self.subTest(value=value), mock.patch.dict(os.environ, {watch.PARAM_DRY_RUN_ENV: value}):
                self.assertEqual(dry, watch.script_dry_run())
        for value in ("maybe", "on", "2"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {watch.PARAM_DRY_RUN_ENV: value}):
                out, err = io.StringIO(), io.StringIO()
                self.assertEqual(2, watch.run_script(out=out, err=err))
                self.assertEqual("", out.getvalue())
                self.assertIn(watch.PARAM_DRY_RUN_ENV, err.getvalue())
        self.assertEqual([], self.reads)

    def test_a_missing_broker_url_or_schedule_run_starts_no_run(self):
        with mock.patch.dict(os.environ, {watch.BROKER_URL_ENV: " "}):
            code, out, err = self.run_once()
        self.assertEqual((2, ""), (code, out))
        self.assertIn(watch.BROKER_URL_ENV, err)
        with mock.patch.object(report_status, "task_trigger_stream", lambda: None):
            code, out, err = self.run_once()
        self.assertEqual((2, ""), (code, out))
        self.assertIn("names no built-in schedule run", err)
        self.assertEqual([], self.reads)

    def test_a_store_or_state_that_cant_be_read_fails_the_run(self):
        def unavailable(*args, **kwargs):
            raise report_status.ReportStoreUnavailable("the report store is unavailable: HTTP 503", 503)

        def unusable():
            raise RuntimeError("managed_repos holds a value this image cannot use")

        for name, patcher in (
            ("store", mock.patch.object(self.store, "latest_writer", unavailable)),
            ("key", mock.patch.object(watch, "publish_repo", unusable)),
        ):
            with self.subTest(name=name), patcher:
                code, out, err = self.run_once()
                self.assertEqual((1, ""), (code, out))
                self.assertIn("the run state could not be read", err)
        for data in (b"not json", b'{"version": 2}', b"[]"):
            with self.subTest(data=data):
                self.store.records["state-" + self.PRIOR_RUN] = data
                code, out, err = self.run_once()
                self.assertEqual((1, ""), (code, out))
                self.assertIn("state-task-0", err)
        self.assertEqual([], self.store.writes)

    def test_the_store_key_is_read_fail_closed(self):
        import gitops_workspace

        with mock.patch.object(watch, "publish_repo", PUBLISH_REPO):
            for answer, want in ((None, watch.NO_FORGE_REPO), ("acme/infra", "acme/infra")):
                with self.subTest(answer=answer), mock.patch.object(gitops_workspace, "report_publish_repository", return_value=answer):
                    self.assertEqual(want, watch.publish_repo())

    def test_main_with_no_arguments_runs_script_mode(self):
        with mock.patch.object(watch, "run_script", return_value=0) as run, mock.patch.object(sys, "argv", ["listing_none_watch.py"]):
            self.assertEqual(0, watch.main())
        run.assert_called_once_with()
        with mock.patch.object(watch, "run_script", return_value=0) as run:
            self.assertEqual(0, watch.main(["--dry-run"]))
        run.assert_called_once_with(force_dry_run=True)
        os.environ.pop(watch.SCRIPT_MODE_ENV)
        stderr = io.StringIO()
        with mock.patch.object(watch, "run_script") as run, mock.patch.object(sys, "stderr", stderr):
            self.assertEqual(2, watch.main(["--dry-run"]))
        run.assert_not_called()
        self.assertIn(watch.SCRIPT_MODE_ENV, stderr.getvalue())
        stdout = io.StringIO()
        with mock.patch.object(sys, "stdout", stdout), self.assertRaises(SystemExit):
            watch.main(["--help"])
        self.assertIn("--dry-run", stdout.getvalue())


PUBLISH_REPO = watch.publish_repo


class ReadListingTest(unittest.TestCase):
    """The route read: the listing off is quiet, any other failure fails the run."""

    def setUp(self):
        for name, value in (("authorization_headers", lambda: {"Authorization": "Bearer b"}),
                            ("task_credential_headers", lambda path: {"X-Kube-Agents-Task-Credential": "t"})):
            patcher = mock.patch.object(client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.requests = []

    def answering(self, outcome):
        def open_request(request):
            self.requests.append(request)
            if isinstance(outcome, BaseException):
                raise outcome
            return io.BytesIO(json.dumps(outcome).encode())

        return mock.patch.object(client, "open_broker_request", open_request)

    def test_the_route_is_read_whole_with_both_credentials(self):
        view = {"repositories": [], "countedNone": [], "noneBound": 3, "noneBoundExceeded": False}
        with self.answering(view):
            self.assertEqual(view, watch.read_listing(URL + "/"))
        (request,) = self.requests
        self.assertEqual("GET", request.get_method())
        self.assertEqual(URL + "/v1/helpers/listing-none-watch/listing", request.full_url)
        self.assertEqual(client.LISTING_NONE_WATCH_LISTING_ROUTE, "/v1/helpers/listing-none-watch/listing")
        self.assertEqual("Bearer b", request.get_header("Authorization"))
        self.assertEqual("t", request.get_header("X-kube-agents-task-credential"))

    def test_a_listing_the_install_has_off_is_quiet_and_any_other_refusal_fails(self):
        code = "PROPOSAL_LISTING_UNAVAILABLE"
        off = {"error": "the listing is off", "code": code, "detail": "the listing is off (CREDENTIAL_PROXY_VCS_PROPOSAL_LISTING)"}
        with self.answering(refusal(503, off)), self.assertRaises(watch.ListingOff):
            watch.read_listing(URL)
        for body in (
            # The same code from a broker that keeps none for another reason: no detail.
            {"error": "the listing of open proposals is not kept on this broker", "code": code},
            {"error": "x", "code": "BROKER_UNREACHABLE", "detail": "the listing is off"},
            {"error": "x", "code": code, "detail": 7},
            {"status": "blocked", "code": "SECURITY_POLICY_BLOCKED", "message": "This read is the listing-none watch script's"},
            b"not json",
        ):
            with self.subTest(body=body), self.answering(refusal(403, body)), self.assertRaises(watch.ListingUnread) as caught:
                watch.read_listing(URL)
            self.assertIn("HTTP 403", str(caught.exception))
        for failure in (urllib.error.URLError("refused"), OSError("reset"), client.TokenUnavailable("no token")):
            with self.subTest(failure=failure), self.answering(failure), self.assertRaises(watch.ListingUnread):
                watch.read_listing(URL)

    def test_the_run_on_an_off_listing_prints_silent_and_writes_nothing_and_another_failure_is_exit_1(self):
        store = FakeStore()
        with mock.patch.dict(os.environ, {watch.SCRIPT_MODE_ENV: "t", watch.BROKER_URL_ENV: URL}, clear=True), \
                mock.patch.object(report_status, "task_trigger_stream", lambda: STREAM), \
                mock.patch.object(report_status, "task_id_from_credential", lambda: "task-1"), \
                mock.patch.object(report_status, "BrokerReportStore", lambda url, log=None: store), \
                mock.patch.object(watch, "publish_repo", lambda: REPO):
            off = {"code": "PROPOSAL_LISTING_UNAVAILABLE", "detail": "the listing is off (X)"}
            for outcome, want in ((refusal(503, off), (0, "[SILENT]\n", "")), (refusal(502, {"error": "the proposal listing could not be read"}), (1, "", None))):
                with self.subTest(want=want[0]), self.answering(outcome):
                    out, err = io.StringIO(), io.StringIO()
                    got = (watch.run_script(out=out, err=err), out.getvalue(), err.getvalue())
                    self.assertEqual(want[:2], got[:2])
                    if want[2] is not None:
                        self.assertEqual(want[2], got[2])
                    else:
                        self.assertEqual(1, len(got[2].splitlines()), got[2])
                        self.assertIn("HTTP 502", got[2])
        self.assertEqual([], store.writes)


class SharedWithTheSweepTest(unittest.TestCase):
    """One set of texts, and the same names for the broker's fields."""

    def test_the_sweep_says_what_the_row_says(self):
        names = [n for n in dir(watch) if n.startswith("LISTING_NONE_")]
        self.assertGreater(len(names), 20)
        for name in names:
            with self.subTest(name=name):
                self.assertIs(getattr(watch, name), getattr(gate, name))

    def test_the_fields_and_forges_are_the_sweeps_and_the_brokers(self):
        for name in ("LISTING_COUNTED_NONE_FIELD", "LISTING_BOUND_EXCEEDED_FIELD", "LISTING_BOUND_FIELD",
                     "LISTING_REPOSITORIES_FIELD", "LISTING_REPOSITORY_FIELD", "LISTING_PATH_FIELD",
                     "LISTING_REASON_FIELD", "LISTING_SINCE_FIELD", "LISTING_STATE_FIELD", "LISTING_STATE_UNKNOWN",
                     "LISTING_KEY_SEPARATOR", "LISTING_KEY_HOST_SEPARATOR", "LISTING_OFF_CODE",
                     "LISTING_OFF_DETAIL_PREFIX", "FORGE_NAMES", "FORGE_NAME_HOSTLESS"):
            with self.subTest(name=name):
                self.assertEqual(getattr(gate, name), getattr(watch, name))
        self.assertEqual(proposal_listing.COUNTED_NONE_FIELD, watch.LISTING_COUNTED_NONE_FIELD)
        self.assertEqual(proposal_listing.REPOSITORIES_FIELD, watch.LISTING_REPOSITORIES_FIELD)
        self.assertEqual(proposal_listing.NONE_BOUND_FIELD, watch.LISTING_BOUND_FIELD)
        self.assertEqual(proposal_listing.NONE_BOUND_EXCEEDED_FIELD, watch.LISTING_BOUND_EXCEEDED_FIELD)
        self.assertEqual(proposal_listing.STATE_UNKNOWN, watch.LISTING_STATE_UNKNOWN)
        self.assertEqual(vcs_broker.PROPOSAL_LISTING_UNAVAILABLE_CODE, watch.LISTING_OFF_CODE)
        self.assertEqual(vcs_broker.PROPOSAL_LISTING_OFF_DETAIL_PREFIX, watch.LISTING_OFF_DETAIL_PREFIX)

    def test_the_store_constants_are_report_status_s(self):
        import audit_report
        import audit_report_store

        self.assertEqual(audit_report.NO_FORGE_REPO, watch.NO_FORGE_REPO)
        self.assertEqual(http.HTTPStatus.CONFLICT, watch.STORE_CONFLICT_STATUS)
        # The store refuses a second, different state record with that status.
        self.assertEqual(audit_report_store.SEED_RUN, report_status.SEED_RUN)
        self.assertEqual(report_status.STATE_RECORD_PREFIX, "state-")
        for key in ("audit_id", "repo", "finished_at", "partial", "coverage_gaps", "silent_ok", "run_id"):
            with self.subTest(key=key):
                self.assertIn(key, json.loads(watch.run_envelope("s", "r", "t", [], datetime(2026, 1, 1, tzinfo=timezone.utc))))


if __name__ == "__main__":
    unittest.main()
