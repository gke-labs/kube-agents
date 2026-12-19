"""Tests for forge_budget: the broker's one count of forge calls.

Priorities, the reserve, the allowance and its shares, the forge-reported
pace, the hold answer, a refusal by the forge, and the metered transport.
"""

from __future__ import annotations

import threading
import unittest
from unittest import mock
from types import SimpleNamespace

import forge_budget
from forge_budget import ForgeBudget, MeteredTransport, QuotaKey
import providers
from providers import Forge
from workspace_paths import WorkspaceError

GitLabForge = next(cls for cls in providers.AVAILABLE if cls.name == "gitlab")

KEY = QuotaKey("github.com", "acme")
PROVIDER = "github"
START = 1_800_000_000.0


class Clock:
    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def reading(limit, remaining, reset_at):
    return SimpleNamespace(limit=limit, remaining=remaining, reset_at=reset_at)


class BudgetCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.budget = ForgeBudget(self.clock, calls_per_window=5000, monotonic=self.clock)

    def admit(self, job: str = "") -> None:
        with self.budget.named(job):
            self.budget.admit(KEY, PROVIDER)

    def admitted(self, job: str, attempts: int) -> int:
        sent = 0
        for _ in range(attempts):
            try:
                self.admit(job)
            except WorkspaceError:
                break
            sent += 1
        return sent

    def held(self, job: str) -> WorkspaceError:
        with self.assertRaises(WorkspaceError) as caught:
            self.admit(job)
        return caught.exception


class JobNames(unittest.TestCase):
    def test_no_name_is_priority_one_a_listed_name_its_own_and_any_other_the_last(self):
        self.assertEqual(1, forge_budget.job_priority(""))
        self.assertEqual(2, forge_budget.job_priority("issue-poll"))
        self.assertEqual(3, forge_budget.job_priority("revision-check"))
        self.assertEqual(4, forge_budget.job_priority("readings-sweep"))
        self.assertEqual(2, forge_budget.job_priority("readings-listing"))
        self.assertEqual(4, forge_budget.job_priority("made-up"))

    def test_a_header_names_a_listed_job_or_other(self):
        for value, job in ((None, ""), ("", ""), ("  ", ""), ("Issue-Poll", "issue-poll"), (" memory-scan ", "memory-scan"),
                           ("made-up", "other"), ("x" * 200, "other"), ("other", "other")):
            with self.subTest(value=value):
                self.assertEqual(job, forge_budget.job_from_header(value))

    def test_the_reserve_is_a_tenth_with_a_floor_and_never_more_than_half(self):
        for limit, kept in ((12500, 1250), (5000, 500), (2000, 300), (400, 200), (100, 50), (0, 0)):
            with self.subTest(limit=limit):
                self.assertEqual(kept, forge_budget.reserve(limit))


class CallsPerHourSetting(unittest.TestCase):
    NAME = "KUBEAGENTS_FORGE_CALLS_PER_HOUR"

    def test_unset_or_empty_is_the_default_without_a_warning(self):
        for environ in ({}, {self.NAME: ""}, {self.NAME: "   "}):
            with self.subTest(environ=environ), self.assertNoLogs(forge_budget.LOGGER, "WARNING"):
                self.assertEqual(1000, forge_budget.calls_per_hour_setting(environ))

    def test_a_whole_number_inside_the_bounds_is_taken(self):
        for raw, value in (("1", 1), (" 250 ", 250), ("5000", 5000), ("1000000", 1_000_000)):
            with self.subTest(raw=raw), self.assertNoLogs(forge_budget.LOGGER, "WARNING"):
                self.assertEqual(value, forge_budget.calls_per_hour_setting({self.NAME: raw}))

    def test_anything_else_is_the_default_with_one_warning_that_does_not_repeat_the_value(self):
        for raw in ("0", "-5", "+5", "1.5", "1e3", "many", "off", "1000001", "9" * 5000, "\u0661\u0660"):
            with self.subTest(raw=raw[:12]), self.assertLogs(forge_budget.LOGGER, "WARNING") as logs:
                self.assertEqual(1000, forge_budget.calls_per_hour_setting({self.NAME: raw}))
            self.assertEqual(1, len(logs.output))
            self.assertIn(self.NAME, logs.output[0])
            if raw != "0":  # the bounds in the message hold a 0 of their own
                self.assertNotIn(raw, logs.output[0])

    def test_the_figure_is_what_a_forge_with_no_quota_is_counted_against(self):
        budget = ForgeBudget(calls_per_window=forge_budget.calls_per_hour_setting({self.NAME: "400"}))
        budget.observe(KEY, PROVIDER, reading(None, 400, None))
        self.assertEqual({(PROVIDER, "core"): (400, 400)}, budget.quotas())


class Priorities(BudgetCase):
    def test_a_call_with_no_job_is_never_held(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 0, START + 600))
        self.budget.refused(KEY, PROVIDER)
        for _ in range(10_000):
            self.admit()
        self.assertEqual({(1, PROVIDER): 10_000}, self.budget.calls())
        self.assertEqual({}, self.budget.held_calls())

    def test_above_reserve_is_what_the_forge_reported_and_nothing_else(self):
        # No reading: the forge has reported nothing.
        self.assertFalse(self.budget.above_reserve(KEY))
        self.budget.observe(KEY, PROVIDER, reading(5000, 501, self.clock.now + 600))
        self.assertTrue(self.budget.above_reserve(KEY))
        self.assertFalse(self.budget.above_reserve(QuotaKey("github.com", "other")))
        self.budget.observe(KEY, PROVIDER, reading(5000, 500, self.clock.now + 600))
        self.assertFalse(self.budget.above_reserve(KEY))
        # A count whose window is over is no longer a report.
        self.budget.observe(KEY, PROVIDER, reading(5000, 4000, self.clock.now + 600))
        self.clock.now += 601
        self.assertFalse(self.budget.above_reserve(KEY))

    def test_the_quota_key_is_the_forge_s_host_and_scope(self):
        scoped = SimpleNamespace(name=PROVIDER, hosts=("github.com",), quota_scope=lambda repo: repo.split("/")[0])
        self.assertEqual(KEY, forge_budget.quota_key(scoped, "acme/infra"))
        self.assertEqual(QuotaKey("bare"), forge_budget.quota_key(SimpleNamespace(name="bare", hosts=()), "acme/infra"))

    def test_a_named_job_is_held_at_the_reserve_until_the_reset(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 500, START + 600))
        refusal = self.held("issue-poll")
        self.assertEqual((429, "FORGE_RATE_LIMITED"), (refusal.status, refusal.fields["code"]))
        self.assertEqual(START + 600, refusal.fields["retry_at"])
        self.assertEqual("broker", refusal.fields["held_by"])
        self.assertTrue(forge_budget.held_by_broker(refusal))
        self.assertEqual({2: 1}, self.budget.held_calls())
        self.admit()  # priority 1 still goes

    def test_a_forge_refusal_is_not_the_brokers_hold(self):
        self.assertFalse(forge_budget.held_by_broker(WorkspaceError("slow down", status=429, code="FORGE_RATE_LIMITED")))


class Allowance(BudgetCase):
    def test_a_started_broker_has_half_a_window_saved_and_then_refills_evenly(self):
        # 5,000 less the reserve of 500 is 4,500 a window; half is saved.
        self.assertEqual(2250, self.admitted("issue-poll", 5000) + self.admitted("revision-check", 5000)
                         + self.admitted("readings-sweep", 5000))
        self.clock.now += 3600 / 4500 * 30  # thirty calls' worth of time
        # Priority 2 earns 24 of them, a quarter to each of its four jobs (the
        # readings sweep's step-1 listings are the fourth); priority 3 earns 3.
        self.assertEqual(6, self.admitted("issue-poll", 100))
        self.assertEqual(3, self.admitted("revision-check", 100))

    def test_priority_two_cannot_take_the_share_of_three_or_four(self):
        taken = self.admitted("issue-poll", 5000)
        self.assertEqual(1800, taken)  # its four fifths of the 2,250 saved
        self.assertEqual(225, self.admitted("revision-check", 5000))
        self.assertEqual(225, self.admitted("readings-sweep", 5000))

    def test_jobs_of_one_priority_have_equal_parts_and_an_unused_part_passes_on(self):
        self.admitted("issue-poll", 5000)
        self.admitted("revision-check", 5000)
        self.admitted("readings-sweep", 5000)
        self.clock.now += 3600 / 4500 * 300  # 300 calls earned: 240 to priority 2, 60 a job
        self.assertEqual(60, self.admitted("issue-poll", 61) + 0)
        self.assertEqual(60, self.admitted("conversation-sweep", 5000))
        # A part nobody draws fills, then spills to its priority, then to all.
        self.clock.now += 3600
        self.assertGreater(self.admitted("issue-poll", 5000), 600)

    def test_a_hold_for_allowance_says_when_the_next_call_is_earned(self):
        self.admitted("revision-check", 5000)
        refusal = self.held("revision-check")
        # Priority 3 earns a tenth of 4,500 an hour: one call every 8 seconds.
        self.assertGreater(refusal.fields["retry_at"], START)
        self.assertLessEqual(refusal.fields["retry_at"], START + 9)

    def test_a_forge_that_reports_nothing_is_paced_on_the_configured_figure(self):
        budget = ForgeBudget(self.clock)
        sent = 0
        for job in ("issue-poll", "revision-check", "readings-sweep"):
            with budget.named(job):
                while True:
                    try:
                        budget.admit(QuotaKey("gitea.example.com"), "gitea")
                    except WorkspaceError:
                        break
                    sent += 1
        limit = forge_budget.DEFAULT_CALLS_PER_WINDOW
        self.assertEqual((limit - forge_budget.reserve(limit)) // 2, sent)
        self.assertEqual({}, budget.quotas())


class ReportedQuota(BudgetCase):
    def test_what_another_spender_takes_slows_the_named_jobs(self):
        # 4,500 allowed here, but the forge says only 600 are left above nothing: 100 above the reserve.
        self.budget.observe(KEY, PROVIDER, reading(5000, 600, START + 1800))
        self.assertEqual(50, self.admitted("issue-poll", 5000))
        self.clock.now += 180  # a tenth of the time to the reset earns a tenth of what is left above the reserve
        self.assertIn(self.admitted("issue-poll", 5000), (4, 5, 6))

    def test_the_least_remaining_quota_of_a_provider_is_the_one_reported(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 4000, START + 600))
        self.budget.observe(QuotaKey("github.com", "other-owner"), PROVIDER, reading(12500, 900, START + 600))
        self.budget.observe(QuotaKey("gitlab.com"), "gitlab", reading(2000, 1999, START + 60), window=60)
        self.assertEqual({(PROVIDER, "core"): (12500, 900), ("gitlab", "core"): (2000, 1999)}, self.budget.quotas())

    def test_a_count_with_no_reset_is_over_a_window_after_it_was_first_read(self):
        self.budget.observe(KEY, PROVIDER, reading(2000, 250, None))
        for _ in range(4):
            # Later answers, each inside the window, with no reset either.
            self.clock.now += 1200
            self.budget.observe(KEY, PROVIDER, reading(2000, 2000, None))
        self.assertEqual({(PROVIDER, "core"): (2000, 2000)}, self.budget.quotas())
        self.admit("issue-poll")

    def test_a_count_with_no_reset_inside_a_known_window_only_bounds_it(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 300, START + 600))
        # An answer of the same window whose reset header was missing or unreadable.
        self.budget.observe(KEY, PROVIDER, reading(5000, 4000, None))
        self.assertEqual({(PROVIDER, "core"): (5000, 300)}, self.budget.quotas())
        self.budget.observe(KEY, PROVIDER, reading(5000, 250, None))
        self.assertEqual({(PROVIDER, "core"): (5000, 250)}, self.budget.quotas())
        # The window's end is still known: the next window's reading is taken whole.
        self.budget.observe(KEY, PROVIDER, reading(5000, 4999, START + 4200))
        self.assertEqual({(PROVIDER, "core"): (5000, 4999)}, self.budget.quotas())
        # And the known end still ends it: past the reset nothing is reported.
        self.budget.observe(KEY, PROVIDER, reading(5000, 10, START + 4300))
        self.budget.observe(KEY, PROVIDER, reading(5000, 4000, None))
        self.clock.now = START + 4400
        self.assertEqual({}, self.budget.quotas())

    def test_a_quota_whose_window_ended_with_no_call_since_is_not_reported(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 12, START + 60))
        self.clock.now += 3 * 3600
        self.budget.observe(QuotaKey("github.com", "other-owner"), PROVIDER, reading(5000, 4900, self.clock.now + 600))
        self.assertEqual({(PROVIDER, "core"): (5000, 4900)}, self.budget.quotas())

    def test_a_reading_without_a_remaining_count_changes_nothing(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, None, START + 600))
        self.assertEqual({}, self.budget.quotas())

    def test_inside_one_window_the_count_only_goes_down(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 300, START + 600))
        # An answer that left the forge earlier and arrived later.
        self.budget.observe(KEY, PROVIDER, reading(5000, 4000, START + 600))
        self.assertEqual({(PROVIDER, "core"): (5000, 300)}, self.budget.quotas())
        # One of a window already over says nothing of this one.
        self.budget.observe(KEY, PROVIDER, reading(5000, 4900, START - 3000))
        self.assertEqual({(PROVIDER, "core"): (5000, 300)}, self.budget.quotas())
        # The next window's reading is the forge's new count.
        self.budget.observe(KEY, PROVIDER, reading(5000, 4999, START + 4200))
        self.assertEqual({(PROVIDER, "core"): (5000, 4999)}, self.budget.quotas())

    def test_a_hold_at_the_reserve_ends_when_the_window_does(self):
        # Nothing is sent while held, so no answer would ever replace the count.
        self.budget.observe(KEY, PROVIDER, reading(5000, 400, START + 600))
        self.assertEqual(START + 600, self.held("issue-poll").fields["retry_at"])
        self.clock.now = START + 600
        self.admit("issue-poll")
        self.assertEqual({}, self.budget.quotas())

    def test_a_count_with_no_reset_is_kept_for_one_window(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 400, None))
        self.clock.now += 3599
        self.held("issue-poll")
        self.clock.now += 1
        self.admit("issue-poll")

    def test_a_reset_time_no_forge_names_is_dropped_and_the_hold_still_answers(self):
        for reset in (10**20, 10**400, float("inf"), float("nan"), -5, START + 30 * 24 * 3600, True):
            budget = ForgeBudget(self.clock, calls_per_window=5000, monotonic=self.clock)
            with self.subTest(reset=reset):
                budget.observe(KEY, PROVIDER, reading(5000, 400, reset))
                with budget.named("issue-poll"), self.assertRaises(WorkspaceError) as caught:
                    budget.admit(KEY, PROVIDER)
                self.assertTrue(forge_budget.held_by_broker(caught.exception))
                self.assertEqual(START + 60, caught.exception.fields["retry_at"])


class ForgeRefusal(BudgetCase):
    def test_a_refusal_holds_named_jobs_for_a_minute_then_twice_as_long_and_never_past_an_hour(self):
        waits = []
        for _ in range(8):
            self.budget.refused(KEY, PROVIDER)
            refusal = self.held("issue-poll")
            waits.append(refusal.fields["retry_at"] - self.clock.now)
            self.clock.now = refusal.fields["retry_at"]
        self.assertEqual([60, 120, 240, 480, 960, 1920, 3600, 3600], waits)

    def test_a_refusal_with_a_retry_after_holds_for_that_long(self):
        self.budget.refused(KEY, PROVIDER, retry_after=17)
        self.assertEqual(START + 17, self.held("readings-sweep").fields["retry_at"])

    def test_a_refusal_at_zero_remaining_holds_until_the_reset(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 0, START + 900))
        self.budget.refused(KEY, PROVIDER)
        self.assertEqual(START + 900, self.held("issue-poll").fields["retry_at"])

    def test_refusals_without_end_hold_for_the_cap_and_raise_nothing(self):
        for _ in range(2000):
            self.budget.refused(KEY, PROVIDER)
        self.assertEqual(START + 3600, self.held("issue-poll").fields["retry_at"])

    def test_an_answer_with_a_count_ends_the_growth(self):
        self.budget.refused(KEY, PROVIDER)
        self.clock.now += 61
        self.budget.observe(KEY, PROVIDER, reading(5000, 4000, self.clock.now + 600))
        self.budget.refused(KEY, PROVIDER)
        self.assertEqual(self.clock.now + 60, self.held("issue-poll").fields["retry_at"])


class Logs(BudgetCase):
    def test_one_line_when_a_priority_starts_being_held_and_one_when_it_stops(self):
        self.budget.observe(KEY, PROVIDER, reading(5000, 400, START + 600))
        with self.assertLogs(forge_budget.LOGGER, "INFO") as logged:
            for _ in range(5):
                self.held("issue-poll")
        self.assertEqual(1, len(logged.records))
        self.assertIn("holding priority=2", logged.output[0])
        self.assertIn("reason=reserve", logged.output[0])
        self.assertIn("remaining=400", logged.output[0])
        self.budget.observe(KEY, PROVIDER, reading(5000, 5000, START + 4200))
        with self.assertLogs(forge_budget.LOGGER, "INFO") as logged:
            self.admit("issue-poll")
            self.admit("issue-poll")
        self.assertEqual(1, len(logged.records))
        self.assertIn("no longer holding priority=2", logged.output[0])


class Jobs(BudgetCase):
    def test_the_job_is_the_threads_and_ends_with_the_block(self):
        seen = []
        with self.budget.named("issue-poll"):
            worker = threading.Thread(target=lambda: seen.append(self.budget.current_job()))
            worker.start()
            worker.join()
            with self.budget.named("memory-scan"):
                seen.append(self.budget.current_job())
            seen.append(self.budget.current_job())
        seen.append(self.budget.current_job())
        self.assertEqual(["", "memory-scan", "issue-poll", ""], seen)


class Inner:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.reading = None
        # What every answer from here on reports: a new reading for each, as
        # the HTTP transport makes one for each answer that carries a count.
        self.after = None
        self.wait = None
        self.extra = "passed through"

    def api(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if self.after is not None:
            self.reading = SimpleNamespace(**vars(self.after))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def whoami(self):
        self.calls.append(("whoami",))
        return "bot"

    def quota(self):
        return self.reading

    def retry_after(self):
        return self.wait


class Metered(BudgetCase):
    def transport(self, *answers):
        inner = Inner(answers)
        return inner, MeteredTransport(inner, self.budget, KEY, PROVIDER)

    def test_every_call_is_counted_and_its_reading_kept(self):
        inner, transport = self.transport({"a": 1}, [1, 2])
        inner.after = reading(5000, 4321, START + 600)
        self.assertEqual({"a": 1}, transport.api("GET", "repos/acme/infra", params={"page": 1}))
        self.assertEqual([1, 2], transport.api("GET", "repos/acme/infra/pulls"))
        self.assertEqual("bot", transport.whoami())
        self.assertEqual({(1, PROVIDER): 3}, self.budget.calls())
        self.assertEqual({(PROVIDER, "core"): (5000, 4321)}, self.budget.quotas())
        self.assertEqual(("GET", "repos/acme/infra", {"params": {"page": 1}}), inner.calls[0])
        self.assertEqual("passed through", transport.extra)
        self.assertIs(inner.reading, transport.quota())

    def test_a_call_that_brought_no_reading_does_not_replay_an_older_one(self):
        # This transport last read 4,000; another has since read 300, at the reserve.
        inner, transport = self.transport(WorkspaceError("no answer", status=502, code="FORGE_CALL_FAILED"))
        inner.reading = reading(5000, 4000, START + 600)
        self.budget.observe(KEY, PROVIDER, reading(5000, 300, START + 600))
        with self.assertRaises(WorkspaceError):
            transport.api("GET", "repos/acme/infra")
        self.assertEqual({(PROVIDER, "core"): (5000, 300)}, self.budget.quotas())
        self.held("issue-poll")

    def test_a_count_no_forge_keeps_fails_no_call_and_is_not_kept(self):
        inner, transport = self.transport({"a": 1}, {"b": 2})
        inner.after = reading(5000, 10**400, START + 600)
        self.assertEqual({"a": 1}, transport.api("GET", "repos/acme/infra"))
        self.assertEqual({}, self.budget.quotas())
        # A limit like that is ignored and the count beside it kept.
        inner.after = reading(10**400, 4000, START + 600)
        self.assertEqual({"b": 2}, transport.api("GET", "repos/acme/infra"))
        self.assertEqual({(PROVIDER, "core"): (5000, 4000)}, self.budget.quotas())

    def test_a_reading_the_budget_cannot_keep_fails_no_call(self):
        inner, transport = self.transport({"a": 1})
        inner.after = reading(5000, 4000, START + 600)
        with mock.patch.object(self.budget, "observe", side_effect=OverflowError("too large")):
            with self.assertLogs(forge_budget.LOGGER, "WARNING"):
                self.assertEqual({"a": 1}, transport.api("GET", "repos/acme/infra"))

    def test_refusals_that_carry_a_count_still_hold_longer_each_time(self):
        refusals = [WorkspaceError("slow down", status=429, code="FORGE_RATE_LIMITED") for _ in range(4)]
        inner, transport = self.transport(*refusals, {"a": 1}, refusals[0])
        inner.after = reading(5000, 4000, START + 3000)
        waits = []
        for _ in range(4):
            with self.assertRaises(WorkspaceError):
                transport.api("GET", "repos/acme/infra")
            refusal = self.held("issue-poll")
            waits.append(refusal.fields["retry_at"] - self.clock.now)
            self.clock.now = refusal.fields["retry_at"]
        self.assertEqual([60, 120, 240, 480], waits)
        # An answer that is not a refusal ends the growth.
        transport.api("GET", "repos/acme/infra")
        with self.assertRaises(WorkspaceError):
            transport.api("GET", "repos/acme/infra")
        self.assertEqual(self.clock.now + 60, self.held("issue-poll").fields["retry_at"])

    def test_a_held_call_sends_nothing(self):
        inner, transport = self.transport({"a": 1})
        self.budget.observe(KEY, PROVIDER, reading(5000, 100, START + 600))
        with self.budget.named("readings-sweep"), self.assertRaises(WorkspaceError) as caught:
            transport.api("GET", "repos/acme/infra")
        self.assertTrue(forge_budget.held_by_broker(caught.exception))
        # Only this call: a request's earlier calls may have gone out.
        self.assertIn("This call was not sent to the forge; earlier calls of the same request may have been",
                      str(caught.exception))
        self.assertEqual([], inner.calls)
        self.assertEqual({}, self.budget.calls())

    def test_the_forges_refusal_for_rate_limit_holds_the_named_jobs_and_is_raised_as_it_came(self):
        refused = WorkspaceError("slow down", status=429, code="FORGE_RATE_LIMITED")
        inner, transport = self.transport(refused, WorkspaceError("gone", status=404, code="FORGE_NOT_FOUND"))
        inner.wait = 30
        with self.assertRaises(WorkspaceError) as caught:
            transport.api("GET", "repos/acme/infra")
        self.assertIs(refused, caught.exception)
        self.assertEqual(START + 30, self.held("issue-poll").fields["retry_at"])
        # Another refusal is not a rate limit and holds nothing more.
        self.clock.now += 31
        with self.assertRaises(WorkspaceError):
            transport.api("GET", "repos/acme/gone")
        self.admit("issue-poll")

    def test_a_transport_with_no_reading_and_no_wait_still_counts(self):
        class Bare:
            def api(self, method, path, **kwargs):
                raise WorkspaceError("slow down", status=429, code="FORGE_RATE_LIMITED")

            def quota(self):
                raise RuntimeError("unreadable")

        transport = MeteredTransport(Bare(), self.budget, KEY, PROVIDER)
        with self.assertRaises(WorkspaceError):
            transport.api("GET", "x")
        self.assertEqual({(1, PROVIDER): 1}, self.budget.calls())
        self.assertEqual(START + 60, self.held("issue-poll").fields["retry_at"])


class Resourced:
    """A transport that says which quota each answer described, as the real ones do."""

    def __init__(self, graphql=""):
        self.calls = []
        self.named = None
        self.next = None
        self.fails = None
        self.graphql = graphql

    def api(self, method, path, **kwargs):
        self.calls.append(path)
        if self.next is not None:
            self.named, self.next = self.next, None
        if self.fails is not None:
            raise self.fails
        return {}

    def whoami(self):
        self.api("POST", self.graphql or "user")
        return "bot"

    def whoami_path(self):
        return self.graphql

    def quota(self):
        return None

    def resource_quota(self):
        return self.named


def github_resource(path):
    return {"search/issues": "search", "graphql": "graphql"}.get(path, "core")


class MeteredByResource(BudgetCase):
    """A forge with several quotas is counted in each, and a call spends only its own."""

    SEARCH = QuotaKey("github.com", "acme", "search")
    GRAPHQL = QuotaKey("github.com", "acme", "graphql")

    def transport(self, inner=None, **kwargs):
        inner = inner or Resourced()
        kwargs.setdefault("resource_of", github_resource)
        kwargs.setdefault("windows", {"search": 60.0})
        return inner, MeteredTransport(inner, self.budget, KEY, PROVIDER, 3600.0, **kwargs)

    def scope(self, key):
        return self.budget._scopes[key]

    def test_a_reading_under_a_name_the_forge_does_not_declare_is_not_kept(self):
        inner, transport = self.transport(resources=("core", "search", "graphql"))
        for name in ("zz-1", "zz-2", "code_search"):
            inner.next = (name, reading(10, 9, START + 60))
            transport.api("GET", "repos/acme/infra")
        self.assertEqual({KEY}, set(self.budget._scopes))
        inner.next = ("search", reading(30, 29, START + 60))
        transport.api("GET", "repos/acme/infra")
        self.assertEqual({KEY, self.SEARCH}, set(self.budget._scopes))

    def test_a_search_is_admitted_against_search_while_core_is_at_its_reserve(self):
        inner, transport = self.transport()
        self.budget.observe(KEY, PROVIDER, reading(5000, 100, START + 600))
        with self.budget.named("readings-sweep"):
            with self.assertRaises(WorkspaceError) as caught:
                transport.api("GET", "repos/acme/infra")
            self.assertTrue(forge_budget.held_by_broker(caught.exception))
            transport.api("GET", "search/issues")
        self.assertEqual(["search/issues"], inner.calls)

    def test_a_search_quota_at_its_reserve_holds_searches_and_nothing_else(self):
        inner, transport = self.transport()
        self.budget.observe(self.SEARCH, PROVIDER, reading(30, 1, START + 30), 60.0)
        with self.budget.named("readings-sweep"):
            with self.assertRaises(WorkspaceError) as caught:
                transport.api("GET", "search/issues")
            self.assertTrue(forge_budget.held_by_broker(caught.exception))
            transport.api("GET", "repos/acme/infra")
        self.assertEqual(["repos/acme/infra"], inner.calls)

    def test_each_answer_is_kept_under_the_resource_it_named(self):
        inner, transport = self.transport()
        inner.next = ("core", reading(5000, 4000, START + 600))
        transport.api("GET", "repos/acme/infra")
        inner.next = ("search", reading(30, 28, START + 30))
        transport.api("GET", "search/issues")
        inner.next = ("graphql", reading(5000, 4999, START + 900))
        transport.api("POST", "graphql")
        self.assertEqual((5000, 4000), (self.scope(KEY).limit, self.scope(KEY).remaining))
        self.assertEqual((30, 28), (self.scope(self.SEARCH).limit, self.scope(self.SEARCH).remaining))
        self.assertEqual((5000, 4999), (self.scope(self.GRAPHQL).limit, self.scope(self.GRAPHQL).remaining))
        # Each quota is reported under its own name: a search limit of 30 never stands in for core's.
        self.assertEqual(
            {(PROVIDER, "core"): (5000, 4000), (PROVIDER, "search"): (30, 28), (PROVIDER, "graphql"): (5000, 4999)},
            self.budget.quotas(),
        )

    def test_the_answers_own_word_wins_over_the_routes(self):
        # A route this side places on core, answered by a forge that counted it elsewhere.
        inner, transport = self.transport(resources=("core", "search", "graphql", "code_search"))
        inner.next = ("code_search", reading(10, 9, START + 30))
        transport.api("GET", "search/code")
        self.assertNotIn(KEY, {key for key, scope in self.budget._scopes.items() if scope.remaining is not None})
        self.assertEqual(9, self.scope(QuotaKey("github.com", "acme", "code_search")).remaining)
        self.assertEqual({(PROVIDER, "code_search"): (10, 9)}, self.budget.quotas())

    def test_a_quota_is_counted_over_its_own_window(self):
        inner, transport = self.transport()
        transport.api("GET", "search/issues")
        transport.api("POST", "graphql")
        transport.api("GET", "repos/acme/infra")
        self.assertEqual(60.0, self.scope(self.SEARCH).window)
        self.assertEqual(3600.0, self.scope(self.GRAPHQL).window)
        self.assertEqual(3600.0, self.scope(KEY).window)

    def test_a_search_refusal_holds_searches_and_leaves_core_running(self):
        inner, transport = self.transport()
        inner.fails = WorkspaceError("slow down", status=403, code="FORGE_RATE_LIMITED")
        with self.assertRaises(WorkspaceError):
            transport.api("GET", "search/issues")
        inner.fails = None
        with self.budget.named("issue-poll"):
            with self.assertRaises(WorkspaceError) as caught:
                transport.api("GET", "search/issues")
            self.assertTrue(forge_budget.held_by_broker(caught.exception))
            transport.api("GET", "repos/acme/infra")

    def test_whoami_on_the_graphql_route_spends_graphql(self):
        inner, transport = self.transport(Resourced(graphql="graphql"))
        inner.next = ("graphql", reading(5000, 4999, START + 900))
        self.assertEqual("bot", transport.whoami())
        self.assertEqual(4999, self.scope(self.GRAPHQL).remaining)
        self.assertNotIn(KEY, self.budget._scopes)
        # A transport whose whoami is no route of its own spends the main quota.
        plain, counted = self.transport(Resourced())
        counted.whoami()
        self.assertIn(KEY, self.budget._scopes)

    def test_a_forge_that_cannot_place_a_route_spends_the_main_quota(self):
        def broken(path):
            raise ValueError(path)

        for resource_of in (None, broken, lambda path: "", lambda path: None, lambda path: 7):
            with self.subTest(resource_of=resource_of):
                budget = ForgeBudget(clock=self.clock, monotonic=self.clock)
                inner = Resourced()
                MeteredTransport(inner, budget, KEY, PROVIDER, resource_of=resource_of).api("GET", "search/issues")
                self.assertEqual([KEY], list(budget._scopes))

    def test_metered_reads_the_resources_and_windows_from_the_forge(self):
        forge = SimpleNamespace(
            name=PROVIDER, hosts=("github.com",), quota_scope=lambda repo: repo.split("/")[0],
            quota_window_seconds=3600.0, quota_resource=github_resource, quota_windows={"search": 60.0},
        )
        inner = Resourced()
        transport = forge_budget.metered(self.budget, inner, forge, "acme/infra")
        transport.api("GET", "search/issues")
        self.assertEqual([self.SEARCH], list(self.budget._scopes))
        self.assertEqual(60.0, self.scope(self.SEARCH).window)
        # A forge that names neither is counted in one quota, as before.
        bare = SimpleNamespace(name="gitlab", hosts=("gitlab.com",), quota_scope=lambda repo: "")
        forge_budget.metered(self.budget, Resourced(), bare, "acme/infra").api("GET", "search/issues")
        self.assertIn(QuotaKey("gitlab.com", ""), self.budget._scopes)


class GitLabWindow(BudgetCase):
    """GitLab reports the limit of a minute, so its allowance is earned over a minute."""

    GITLAB = QuotaKey("gitlab.com", "")
    HOURLY = QuotaKey("gitea.example.com", "")
    LIMIT = 100
    # What a window leaves priorities 2 to 4 of that limit, and the issue
    # poll's part of it: four fifths to priority 2, a third of that to each job.
    ALLOWANCE = 50
    POLL_PART = 13

    def setUp(self):
        self.clock = Clock()
        # The figure assumed before a forge reports is calls an hour: sixty
        # times LIMIT is LIMIT a minute, the one the forge then reports, so
        # the first reading changes no limit.
        self.budget = ForgeBudget(self.clock, calls_per_window=self.LIMIT * 60, monotonic=self.clock)

    def gitlab(self):
        return next(iter(GitLabForge.for_config(
            {"forges": [{"provider": "gitlab", "host": "gitlab.com", "token_path": "/nonexistent/token", "allowed_paths": []}]}
        )))

    def hourly(self):
        """A forge with the default window, for the contrast."""
        return SimpleNamespace(name="gitea", hosts=("gitea.example.com",), quota_scope=lambda repo: "")

    def metered(self, forge):
        self.inner = Inner([[]] * 1000)
        return forge_budget.metered(self.budget, self.inner, forge, "acme/infra")

    def report(self) -> None:
        """Every answer from now reports the minute's limit, nearly all left, resetting a minute on."""
        self.inner.after = reading(self.LIMIT, self.LIMIT - 1, self.clock.now + 60)

    def poll(self, transport, attempts: int = 1000) -> int:
        """How many calls of `attempts` the issue poll gets through before the broker holds it."""
        sent = 0
        with self.budget.named("issue-poll"):
            for _ in range(attempts):
                try:
                    transport.api("GET", "projects/acme%2Finfra/issues")
                except WorkspaceError as held:
                    self.assertTrue(forge_budget.held_by_broker(held))
                    break
                sent += 1
        return sent

    def test_the_forge_declares_a_window_of_a_minute(self):
        self.assertEqual(60.0, GitLabForge.quota_window_seconds)
        self.assertEqual(3600.0, Forge.quota_window_seconds)
        self.metered(self.gitlab()).api("GET", "user")
        self.assertEqual(60.0, self.budget._scopes[self.GITLAB].window)
        self.assertEqual("gitlab", self.budget._scopes[self.GITLAB].provider)
        self.assertEqual(self.ALLOWANCE, self.LIMIT - forge_budget.reserve(self.LIMIT))

    def test_a_held_job_earns_its_part_of_the_allowance_every_minute(self):
        transport = self.metered(self.gitlab())
        self.poll(transport)  # spends what the job had saved
        self.assertEqual(0, self.poll(transport))
        for _ in range(3):
            self.clock.now += 60
            # Its own part at least, and with the parts no other job drew at
            # most the minute's whole allowance.
            earned = self.poll(transport)
            self.assertGreaterEqual(earned, self.POLL_PART)
            self.assertLessEqual(earned, self.ALLOWANCE)
            self.assertEqual(0, self.poll(transport))

    def test_a_forge_that_reports_no_quota_gets_the_hourly_figure_spread_over_its_minutes(self):
        self.budget = ForgeBudget(self.clock, monotonic=self.clock)
        transport = self.metered(self.gitlab())
        sent = self.poll(transport)
        scope = self.budget._scopes[self.GITLAB]
        self.assertEqual(60.0, scope.window)
        # A sixtieth of the hour's figure, not the whole of it each minute.
        self.assertEqual(17, scope.limit)
        self.assertEqual(17, round(forge_budget.DEFAULT_CALLS_PER_WINDOW / 60))
        for _ in range(60):
            self.clock.now += 60
            sent += self.poll(transport)
        self.assertIsNone(scope.remaining)
        self.assertGreater(sent, 60)
        self.assertLessEqual(sent, forge_budget.DEFAULT_CALLS_PER_WINDOW)
        # The same figure on a forge counted by the hour is the hour's limit.
        self.metered(self.hourly()).api("GET", "user")
        self.assertEqual(forge_budget.DEFAULT_CALLS_PER_WINDOW, self.budget._scopes[self.HOURLY].limit)

    def test_the_same_limit_counted_over_an_hour_earns_nothing_in_a_minute(self):
        self.budget = ForgeBudget(self.clock, calls_per_window=self.LIMIT, monotonic=self.clock)
        transport = self.metered(self.hourly())
        self.poll(transport)
        self.clock.now += 60
        self.assertEqual(0, self.poll(transport))
        self.assertEqual(3600.0, self.budget._scopes[self.HOURLY].window)

    def test_with_the_forges_own_count_the_job_still_earns_every_minute(self):
        # As gitlab.com answers: each answer carries the minute's count and its reset.
        transport = self.metered(self.gitlab())
        self.report()
        self.poll(transport)
        for _ in range(3):
            self.clock.now += 60
            self.report()
            self.assertGreater(self.poll(transport), 0)
        self.assertEqual([("gitlab", "core")], list(self.budget.quotas()))

    def test_a_hold_on_gitlab_names_a_time_inside_the_minute(self):
        transport = self.metered(self.gitlab())
        self.poll(transport)
        with self.budget.named("issue-poll"), self.assertRaises(WorkspaceError) as caught:
            transport.api("GET", "projects/acme%2Finfra/issues")
        self.assertGreater(caught.exception.fields["retry_at"], START)
        self.assertLessEqual(caught.exception.fields["retry_at"], START + 60)

    def test_the_quota_gauges_are_absent_after_a_minute_without_a_call(self):
        transport = self.metered(self.gitlab())
        self.report()
        transport.api("GET", "user")
        self.assertEqual({("gitlab", "core"): (self.LIMIT, self.LIMIT - 1)}, self.budget.quotas())
        self.clock.now += 61
        self.assertEqual({}, self.budget.quotas())


class Clocks(unittest.TestCase):
    """The wall clock may be stepped; the broker's own intervals are not."""

    def setUp(self):
        self.epoch, self.ticks = Clock(), Clock(50.0)
        self.budget = ForgeBudget(self.epoch, calls_per_window=5000, monotonic=self.ticks)

    def admitted(self, job: str, attempts: int) -> int:
        sent = 0
        for _ in range(attempts):
            try:
                with self.budget.named(job):
                    self.budget.admit(KEY, PROVIDER)
            except WorkspaceError:
                break
            sent += 1
        return sent

    def retry_at(self, job: str) -> float:
        with self.budget.named(job), self.assertRaises(WorkspaceError) as caught:
            self.budget.admit(KEY, PROVIDER)
        return caught.exception.fields["retry_at"]

    def test_a_refusal_hold_lasts_its_time_when_the_wall_clock_is_set_back(self):
        self.budget.refused(KEY, PROVIDER)
        self.assertEqual(START + 60, self.retry_at("issue-poll"))
        self.epoch.now -= 3600
        self.ticks.now += 20
        # Forty seconds are left, told in the wall clock the caller reads.
        self.assertEqual(self.epoch.now + 40, self.retry_at("issue-poll"))
        self.ticks.now += 40
        self.assertEqual(1, self.admitted("issue-poll", 1))

    def test_a_wall_clock_set_forward_refills_nothing_and_ends_no_hold(self):
        self.assertEqual(1800, self.admitted("issue-poll", 5000))
        self.budget.refused(KEY, PROVIDER)
        self.epoch.now += 7200
        self.assertEqual(0, self.admitted("issue-poll", 5000))
        self.assertEqual(self.epoch.now + 60, self.retry_at("issue-poll"))


if __name__ == "__main__":
    unittest.main()
