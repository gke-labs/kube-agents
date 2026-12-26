#!/usr/bin/env python3
"""The walking poll's combined request and its stuck-work check (resolver.py).

Run: python3 -m pytest agents/platform/skills/github-issue-resolver/scripts/test_resolver_combined.py

The broker is faked at `vcs_client.call`, as in `test_resolver`, and
`CombinedForge` adds the `batch-list` verb to that fake: it answers the two
issue shapes from the same table of issues, for the repositories of the hosts
it is told have a combined request, and `combined: false` for the others.

The poll visits `POLL_REPOS_AT_A_TIME` repositories at once and reads their
answers in the order it asked, so the order in which the fake records the
calls of one such set is the threads' and not the poll's. A test that reads
calls of more than one visit or request compares them sorted; a test that
needs the order sets `POLL_REPOS_AT_A_TIME` to 1.
"""

import argparse
import contextlib
import datetime
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import test_resolver as base

resolver = base.resolver
vcs_client = base.vcs_client
issue = base.issue

GITLAB = "gitlab.example.com"
NOW = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gitlab(count, group="acme"):
    """`count` repository names on the combined forge, in sorted order."""
    return [f"{GITLAB}/{group}/r{index:02d}" for index in range(count)]


class CombinedForge(base.FakeForge):
    """`FakeForge` with the batch listing.

    ``combined`` names the hosts that answer a combined request; a repository
    of any other is answered ``combined: false``. ``refuse_shape`` maps a
    shape to a refusal code, or to None for a refusal with no code;
    ``refuse_host`` narrows it to the requests that name that host.
    ``missing`` names repositories the forge has no answer for. ``broker_old``
    answers as a broker from before the ``combined`` field: no top-level
    field, and every entry answered. ``batches`` keeps each request, with the
    job it named.
    """

    def __init__(
        self, *args, combined=(GITLAB,), refuse_shape=None, refuse_host=None, missing=(), broker_old=False, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self.combined = set(combined)
        self.refuse_shape = dict(refuse_shape or {})
        self.refuse_host = refuse_host
        self.missing = set(missing)
        self.broker_old = broker_old
        self.batches = []
        self._guard = threading.Lock()

    def __call__(self, verb, payload, job=""):
        with self._guard:
            if verb != resolver.BATCH_VERB:
                return super().__call__(verb, payload, job)
            self.batches.append((payload, job))
            names = payload["repositories"]
            shape = payload["shape"]
            hosts = {name.split("/")[0] for name in names}
            if shape in self.refuse_shape and (self.refuse_host is None or self.refuse_host in hosts):
                raise vcs_client.VcsError(f"the broker refused {shape}", code=self.refuse_shape[shape])
            entries = [self._entry(name, payload) for name in names]
            answer = {"shape": shape, "repositories": entries}
            if not self.broker_old:
                answer["combined"] = "only"
            return answer

    def _entry(self, name, payload):
        entry = {"repository": name, "forge": "gitlab", "repo": name.split("/", 1)[-1]}
        if name.split("/")[0] not in self.combined and not self.broker_old:
            return {**entry, "combined": False}
        if name in self.missing:
            return {**entry, "missing": True}
        rows = []
        for row in self._rows(name):
            held = set(row["labels"])
            if row["state"] != "open":
                continue
            if payload["shape"] == resolver.BATCH_UNLABELLED and held & set(payload["excludeLabels"]):
                continue
            if payload["shape"] == resolver.BATCH_LABELLED and payload["label"] not in held:
                continue
            rows.append({key: row[key] for key in ("number", "title", "state", "labels", "updated")})
        asked = payload["rows"]
        return {**entry, "issues": rows[:asked], "complete": len(rows) < asked}

    def shapes(self):
        return [payload["shape"] for payload, _ in self.batches]

    def named(self, shape=None):
        return [payload["repositories"] for payload, _ in self.batches if shape in (None, payload["shape"])]


class CombinedTest(base.ResolverTest):
    NO_DEADLINE = 10**9

    def walk(self, forge, repos, combined=True, stuck=False, stuck_after="", run_seconds=None, clock=None, **place):
        fields = {"walk": True, "after": "", "run_seconds": run_seconds, "behind": "", "turn": "", "unfinished": "", "large": ""}
        fields.update(place)
        if combined:
            fields["combined"] = True
        if stuck:
            fields["stuck"] = True
        if stuck_after:
            fields["stuck_after"] = stuck_after
        with contextlib.ExitStack() as stack:
            if clock is not None:
                stack.enter_context(mock.patch.object(resolver, "time", clock))
            stack.enter_context(mock.patch.object(resolver, "POLL_VISIT_GRACE_SECONDS", self.NO_DEADLINE))
            stack.enter_context(mock.patch.object(resolver, "POLL_ANSWER_GRACE_SECONDS", self.NO_DEADLINE))
            return self.drive(resolver.handle_poll, argparse.Namespace(**fields), forge=forge, repos=repos)


class CombinedRequestTest(CombinedTest):
    """Option B: the combined request says which repositories have nothing to pick up."""

    def test_a_repository_the_combined_request_answers_empty_is_not_listed(self):
        repos = gitlab(4)
        forge = CombinedForge(issues={repos[2]: [issue(7, labels=["bug"])]})
        payload, _ = self.walk(forge, repos)
        # One request for the four; only the repository with a row is listed.
        self.assertEqual(forge.named(), [repos])
        self.assertEqual(base._listed(forge), [repos[2]])
        self.assertEqual((payload["status"], payload["repository"], payload["issue_number"]), ("FOUND", repos[2], 7))
        self.assertEqual(payload["walk"]["combined"], 3)
        # The walk counts a repository answered so as it counts one it listed.
        self.assertEqual(
            {key: payload["walk"][key] for key in ("after", "finished", "seen", "of", "stopped")},
            {"after": repos[3], "finished": 4, "seen": 4, "of": 4, "stopped": ""},
        )

    def test_the_answer_is_the_one_the_poll_gives_without_the_combined_request(self):
        repos = gitlab(6) + ["org/hub"]
        issues = {
            repos[1]: [issue(3, labels=["priority:p1"]), issue(4, labels=[resolver.ESCALATION_NEEDED])],
            repos[4]: [issue(9, labels=["priority:p0"], created="2026-08-03T00:00:00Z")],
            "org/hub": [issue(1)],
        }
        for refuse in ({}, {repos[5]: "FORGE_NOT_FOUND"}):
            with self.subTest(refuse=refuse):
                # A repository the forge refuses is one its combined request has no answer for.
                asked, _ = self.walk(CombinedForge(issues=issues, refuse=refuse, missing=list(refuse)), repos)
                plain, _ = self.walk(CombinedForge(issues=issues, refuse=refuse), repos, combined=False)
                self.assertEqual(asked.pop("walk")["combined"], 4 - len(refuse))
                self.assertEqual(asked["unreachable_repos"], list(refuse))
                self.assertEqual(plain.pop("walk")["combined"], 0)
                self.assertEqual(asked, plain)
                self.assertEqual(asked["issue_number"], 9)

    def test_the_request_names_the_skip_labels_one_row_and_the_poll_s_job(self):
        repos = gitlab(2)
        forge = CombinedForge()
        self.walk(forge, repos)
        self.assertEqual(
            forge.batches,
            [
                (
                    {
                        "repositories": repos,
                        "shape": "issues-unlabelled",
                        "combined": "only",
                        "excludeLabels": resolver.SKIP_LABELS,
                        "rows": 1,
                    },
                    resolver.FORGE_JOB_ISSUE_POLL,
                )
            ],
        )
        self.assertEqual(len(resolver.SKIP_LABELS), 7)

    def test_a_request_names_thirteen_repositories_of_one_forge(self):
        repos = gitlab(30) + [f"other.example.com/acme/r{index}" for index in range(3)] + ["org/a", "org/b"]
        forge = CombinedForge(combined=(GITLAB, "other.example.com"))
        payload, _ = self.walk(forge, repos)
        ordered = sorted(repos)
        hosted = [name for name in ordered if name.startswith(GITLAB)]
        self.assertEqual(
            sorted(forge.named()),
            sorted([hosted[:13], hosted[13:26], hosted[26:], ordered[-3:], ["org/a", "org/b"]]),
        )
        # The two with no host are on a forge with no combined request: listed as before.
        self.assertEqual(sorted(base._listed(forge)), ["org/a", "org/b"])
        self.assertEqual((payload["walk"]["combined"], payload["walk"]["seen"]), (33, 35))

    def test_which_names_share_a_request_does_not_depend_on_which_visit_asks_first(self):
        # The visits of one set run at once, and any of them can be the first to ask.
        repos = gitlab(30)
        for first in (4, 0, 12, 20, 29):
            with self.subTest(first=first):
                forge = CombinedForge()
                with mock.patch.object(vcs_client, "call", forge):
                    resolver._combined_begin(repos, True)
                    for index in [first] + list(range(30)):
                        self.assertEqual(resolver._combined_answer(repos[index]), resolver._COMBINED_QUIET)
                    resolver._combined_begin([], False)
                # Three requests for 30 repositories, the same three whoever asked first.
                self.assertEqual(sorted(forge.named()), [repos[:13], repos[13:26], repos[26:]])

    def test_every_repository_is_named_once_in_requests_of_one_forge_and_thirteen_at_most(self):
        repos = sorted(gitlab(40) + gitlab(7, "b") + [f"other.example.com/acme/r{index}" for index in range(15)])
        forge = CombinedForge(combined=(GITLAB, "other.example.com"))
        payload, _ = self.walk(forge, repos, after=repos[30])
        named = forge.named()
        self.assertEqual(sorted(name for names in named for name in names), repos)
        self.assertEqual({len({name.split("/")[0] for name in names}) for names in named}, {1})
        self.assertLessEqual(max(len(names) for names in named), 13)
        # 47 on one host and 15 on the other: 4 requests and 2, and no more.
        self.assertEqual(len(named), 6)
        self.assertEqual((payload["walk"]["combined"], payload["walk"]["seen"]), (62, 62))

    def test_a_repository_is_asked_once_in_a_run_that_starts_part_of_the_way(self):
        repos = gitlab(20)
        forge = CombinedForge()
        payload, _ = self.walk(forge, repos, after=repos[9])
        asked = [name for names in forge.named() for name in names]
        self.assertEqual(sorted(asked), repos)
        self.assertEqual(payload["walk"]["combined"], 20)

    def test_a_repository_that_holds_only_skipped_issues_has_nothing_to_pick_up(self):
        repos = gitlab(1)
        forge = CombinedForge(issues={repos[0]: [issue(1, labels=["agent:audit"]), issue(2, labels=[resolver.IN_PROGRESS])]})
        payload, _ = self.walk(forge, repos)
        self.assertEqual((payload["status"], forge.verbs()), ("NO_ISSUES", []))

    def test_a_poll_the_gate_did_not_hand_the_flag_asks_no_combined_request(self):
        repos = gitlab(3)
        forge = CombinedForge()
        payload, _ = self.walk(forge, repos, combined=False, stuck=True)
        self.assertEqual(forge.batches, [])
        self.assertEqual(sorted(base._listed(forge)), repos)
        self.assertEqual(payload["walk"]["combined"], 0)
        self.assertNotIn("stuck", payload["walk"])

    def test_a_plain_poll_asks_no_combined_request_and_answers_as_before(self):
        repos = gitlab(3)
        issues = {repos[1]: [issue(5)]}
        forge = CombinedForge(issues=issues)
        payload, _ = self.drive(resolver.handle_poll, argparse.Namespace(combined=True, stuck=True), forge=forge, repos=repos)
        before = base.FakeForge(issues=issues)
        expected, _ = self.drive(resolver.handle_poll, argparse.Namespace(), forge=before, repos=repos)
        self.assertEqual(forge.batches, [])
        self.assertEqual(payload, expected)
        # The same calls, each once; three visits at once record them in the threads' order.
        self.assertEqual(sorted(map(repr, forge.calls)), sorted(map(repr, before.calls)))

    # -- the fallback: one repository at a time ------------------------------

    def test_a_forge_with_no_combined_request_is_asked_once_and_listed_as_before(self):
        repos = base._repos(30)
        forge = CombinedForge()
        payload, _ = self.walk(forge, repos)
        before = base.FakeForge()
        self.walk(before, repos, combined=False)
        # One request, answered `combined: false` at no forge call; no second one.
        self.assertEqual(forge.named(), [repos[:13]])
        self.assertEqual(sorted(map(repr, forge.calls)), sorted(map(repr, before.calls)))
        self.assertEqual(payload["walk"]["combined"], 0)

    def test_a_forge_that_refuses_the_filter_is_listed_one_by_one_for_the_run(self):
        repos = gitlab(30) + [f"other.example.com/acme/r{index}" for index in range(3)]
        forge = CombinedForge(
            combined=(GITLAB, "other.example.com"),
            refuse_shape={"issues-unlabelled": "FORGE_FILTER_UNSUPPORTED"},
            refuse_host=GITLAB,
        )
        payload, _ = self.walk(forge, repos)
        # One refused request for that forge, then every repository of it is listed.
        self.assertEqual(len([names for names in forge.named() if names[0].startswith(GITLAB)]), 1)
        self.assertEqual(sorted(base._listed(forge)), gitlab(30))
        # The other forge keeps its combined request.
        self.assertEqual(payload["walk"]["combined"], 3)
        self.assertEqual((payload["status"], payload["unreachable_repos"]), ("NO_ISSUES", []))
        self.assertIn("FORGE_FILTER_UNSUPPORTED", self.stderr)

    def test_any_other_refusal_of_the_request_is_the_same_fallback(self):
        repos = gitlab(15)
        for code in ("FORGE_UNSUPPORTED", "FORGE_CALL_FAILED", "REPOSITORY_NOT_FOUND", "BROKER_ROUTE_UNSUPPORTED", None):
            with self.subTest(code=code):
                forge = CombinedForge(issues={repos[14]: [issue(2)]}, refuse_shape={"issues-unlabelled": code})
                payload, _ = self.walk(forge, repos)
                self.assertEqual(len(forge.batches), 1)
                self.assertEqual(sorted(base._listed(forge)), repos)
                self.assertEqual((payload["status"], payload["issue_number"]), ("FOUND", 2))

    def test_an_answer_that_is_not_one_entry_for_each_name_is_the_same_fallback(self):
        repos = gitlab(3)
        for answer in ({"repositories": [{}]}, {"repositories": "x"}, [], {"combined": "only", "repositories": [1, 2, 3]}):
            with self.subTest(answer=answer):
                forge = CombinedForge()
                with mock.patch.object(CombinedForge, "_entry", side_effect=AssertionError):
                    real = forge.__class__.__call__

                    def call(verb, payload, job="", forge=forge, answer=answer):
                        if verb == resolver.BATCH_VERB:
                            forge.batches.append((payload, job))
                            return answer
                        return real(forge, verb, payload, job)

                    payload, _ = self.drive_with(call, forge, repos)
                self.assertEqual(len(forge.batches), 1)
                self.assertEqual(sorted(base._listed(forge)), repos)
                self.assertEqual(payload["walk"]["combined"], 0)

    def drive_with(self, call, forge, repos):
        args = argparse.Namespace(walk=True, after="", run_seconds=None, behind="", turn="", unfinished="", large="", combined=True)
        self.forge = forge
        out = base.io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(base.io.StringIO()), mock.patch.object(
            vcs_client, "call", call
        ), mock.patch.object(resolver, "get_managed_repos", return_value=list(repos)):
            resolver.handle_poll(args)
        return json.loads(out.getvalue()), None

    def test_a_broker_from_before_the_combined_field_is_read_and_not_asked_again(self):
        repos = gitlab(20)
        forge = CombinedForge(broker_old=True, issues={repos[0]: [issue(1)]})
        payload, _ = self.walk(forge, repos)
        # Its entries are the forge's answers: the first thirteen are used.
        self.assertEqual(forge.named(), [repos[:13]])
        self.assertEqual(sorted(base._listed(forge)), [repos[0]] + repos[13:])
        self.assertEqual(payload["walk"]["combined"], 12)

    def test_a_repository_the_forge_has_no_answer_for_is_visited_and_named_as_before(self):
        repos = gitlab(3)
        forge = CombinedForge(missing=[repos[1]], refuse={repos[1]: "FORGE_NOT_FOUND"})
        payload, _ = self.walk(forge, repos)
        # Its own calls, refused as they are without the combined request; no other is listed.
        self.assertEqual({payload["repository"] for _, payload in forge.calls}, {repos[1]})
        self.assertEqual(payload["unreachable_repos"], [repos[1]])
        self.assertEqual(payload["walk"]["combined"], 2)

    def test_an_answer_that_may_hold_more_or_has_no_rows_field_is_not_quiet(self):
        repos = gitlab(3)
        forge = CombinedForge()
        entries = [
            {"repository": repos[0], "issues": [], "complete": False},
            {"repository": repos[1], "complete": True},
            {"repository": repos[2], "issues": [], "complete": True},
        ]
        with mock.patch.object(CombinedForge, "_entry", side_effect=entries):
            payload, _ = self.walk(forge, repos)
        self.assertEqual(sorted(base._listed(forge)), repos[:2])
        self.assertEqual(payload["walk"]["combined"], 1)

    # -- a rate limit stops asking that forge for the run -------------------

    def test_a_rate_limit_on_the_request_asks_that_forge_nothing_more_in_the_run(self):
        # Three groups on the one host are three quotas to the walk, and one forge.
        repos = gitlab(2, "a") + gitlab(2, "b") + gitlab(2, "c") + ["org/hub"]
        forge = CombinedForge(
            refuse_shape={"issues-unlabelled": "FORGE_RATE_LIMITED"}, refuse_host=GITLAB, issues={"org/hub": [issue(1)]}
        )
        payload, _ = self.walk(forge, repos)
        # One refused request; no second request and no listing on that host.
        self.assertEqual(len([names for names in forge.named() if names[0].startswith(GITLAB)]), 1)
        self.assertEqual(base._listed(forge), ["org/hub"])
        walk = payload["walk"]
        self.assertEqual(sorted(walk["behind"]), [f"{GITLAB}/a", f"{GITLAB}/b", f"{GITLAB}/c"])
        self.assertEqual((walk["held_at"], walk["seen"], walk["combined"]), (repos[0], 1, 0))
        # The other forge is still polled, and its issue is found.
        self.assertEqual((payload["status"], payload["repository"]), ("FOUND", "org/hub"))

    def test_a_repository_found_with_work_is_not_listed_once_a_rate_limit_answered_for_its_forge(self):
        repos = gitlab(3)
        forge = CombinedForge(issues={repos[1]: [issue(7)]})
        with mock.patch.object(vcs_client, "call", forge):
            resolver._combined_begin(repos, True)
            self.assertEqual(resolver._combined_answer(repos[0]), resolver._COMBINED_QUIET)
            # A later request, or the stuck-work check, met the rate limit.
            resolver._combined_held.add(GITLAB)
            self.assertEqual(resolver._combined_answer(repos[1]), resolver._COMBINED_HELD)
            self.assertEqual(resolver._visit(repos[1], True)[0], resolver._VISIT_HELD)
            # What the forge already said is nothing to pick up stays said.
            self.assertEqual(resolver._combined_answer(repos[2]), resolver._COMBINED_QUIET)
            resolver._combined_begin([], False)
        self.assertEqual((forge.calls, len(forge.batches)), ([], 1))

    def test_a_request_that_does_not_end_keeps_no_other_forge_waiting(self):
        repos = gitlab(1) + ["org/hub"]
        release, asked = threading.Event(), threading.Event()

        class Stalled(CombinedForge):
            def __call__(self, verb, payload, job=""):
                if verb == resolver.BATCH_VERB and payload["repositories"][0].startswith(GITLAB):
                    asked.set()
                    release.wait(30)
                return super().__call__(verb, payload, job)

        answers = {}
        with mock.patch.object(vcs_client, "call", Stalled()):
            resolver._combined_begin(repos, True)
            slow = threading.Thread(target=lambda: answers.update(slow=resolver._combined_answer(repos[0])))
            slow.start()
            self.assertTrue(asked.wait(30))
            other = threading.Thread(target=lambda: answers.update(other=resolver._combined_answer("org/hub")))
            other.start()
            other.join(30)
            try:
                self.assertEqual(answers, {"other": resolver._COMBINED_VISIT})
            finally:
                release.set()
                slow.join(30)
                other.join(30)
            self.assertEqual(answers["slow"], resolver._COMBINED_QUIET)
            resolver._combined_begin([], False)

    def test_a_run_the_rate_limit_stopped_everywhere_is_the_quiet_answer_the_gate_reads_as_a_pause(self):
        repos = gitlab(3)
        forge = CombinedForge(refuse_shape={"issues-unlabelled": "FORGE_RATE_LIMITED"})
        payload, code = self.walk(forge, repos)
        self.assertEqual((payload["status"], code, forge.calls, len(forge.batches)), ("NO_ISSUES", None, [], 1))
        self.assertEqual((payload["walk"]["stopped"], payload["walk"]["seen"]), ("held", 0))


class StuckWorkCheckTest(CombinedTest):
    """The stuck-work check: stale claims in repositories the combined request leaves unlisted."""

    def stale(self, number=4):
        return issue(number, labels=[resolver.IN_PROGRESS])

    def test_without_the_check_a_stale_claim_in_an_unlisted_repository_stays(self):
        repos = gitlab(2)
        forge = CombinedForge(issues={repos[0]: [self.stale()]})
        payload, _ = self.walk(forge, repos)
        self.assertEqual(forge.calls, [])
        self.assertNotIn("stuck", payload["walk"])

    def test_the_check_escalates_a_stale_claim_from_the_combined_answer(self):
        repos = gitlab(3)
        fresh = issue(5, labels=[resolver.IN_PROGRESS], updated=NOW)
        forge = CombinedForge(issues={repos[1]: [self.stale(), fresh]})
        payload, _ = self.walk(forge, repos, stuck=True)
        self.assertEqual(
            forge.batches[0],
            (
                {
                    "repositories": repos,
                    "shape": "issues-labelled",
                    "combined": "only",
                    "label": resolver.IN_PROGRESS,
                    "rows": 20,
                },
                resolver.FORGE_JOB_ISSUE_POLL,
            ),
        )
        # The check first, then the walk's question.
        self.assertEqual(forge.shapes(), ["issues-labelled", "issues-unlabelled"])
        # No listing: the comment, then the label move, for the stale one alone.
        self.assertEqual(forge.verbs(), ["issue-comment", "issue-update"])
        self.assertEqual([payload["number"] for _, payload in forge.calls], [4, 4])
        self.assertEqual(forge.issues[repos[1]][0]["labels"], [resolver.ESCALATION_NEEDED])
        self.assertEqual(forge.issues[repos[1]][1]["labels"], [resolver.IN_PROGRESS])
        self.assertEqual(payload["walk"]["stuck"], {"done": True})
        self.assertEqual(payload["status"], "NO_ISSUES")

    def test_a_repository_that_may_hold_more_claims_takes_the_swept_listing(self):
        repos = gitlab(1)
        claims = [issue(number, labels=[resolver.IN_PROGRESS], updated=NOW) for number in range(1, 21)]
        forge = CombinedForge(issues={repos[0]: claims + [self.stale(30)]})
        self.walk(forge, repos, stuck=True)
        swept = forge.payloads("issue-list")
        self.assertEqual(swept, [{"labels": [resolver.IN_PROGRESS], "limit": 100, "repository": repos[0]}])
        self.assertEqual([payload["number"] for payload in forge.payloads("issue-update")], [30])

    def test_the_check_goes_through_the_whole_list_whatever_the_walk_s_position(self):
        repos = gitlab(30)
        forge = CombinedForge(issues={repos[0]: [self.stale()], repos[29]: [self.stale()]})
        payload, _ = self.walk(forge, repos, stuck=True, after=repos[20])
        # Three requests at once: each set once, whole, in the threads' order.
        self.assertEqual(sorted(forge.named("issues-labelled")), [repos[:13], repos[13:26], repos[26:]])
        self.assertEqual(sorted(update["repository"] for update in forge.payloads("issue-update")), [repos[0], repos[29]])
        self.assertEqual(payload["walk"]["stuck"], {"done": True})

    def test_a_rate_limit_stops_the_check_and_the_next_run_goes_on_from_there(self):
        repos = gitlab(30)

        class Limited(CombinedForge):
            def __call__(self, verb, payload, job=""):
                if verb == resolver.BATCH_VERB and payload["shape"] == "issues-labelled" and payload["repositories"][0] == repos[13]:
                    self.batches.append((payload, job))
                    raise vcs_client.VcsError("held", code="FORGE_RATE_LIMITED")
                return super().__call__(verb, payload, job)

        forge = Limited(issues={repos[0]: [self.stale()], repos[29]: [self.stale()]})
        with mock.patch.object(resolver, "POLL_REPOS_AT_A_TIME", 1):
            payload, _ = self.walk(forge, repos, stuck=True)
        # The first set was checked; the check stops in front of the refused one.
        self.assertEqual(payload["walk"]["stuck"], {"done": False, "after": repos[12]})
        self.assertEqual(forge.named("issues-labelled"), [repos[:13], repos[13:26]])
        self.assertEqual([payload["repository"] for payload in forge.payloads("issue-update")], [repos[0]])
        # And the walk asks that forge nothing in this run: the rate limit answered for it.
        self.assertEqual((forge.named("issues-unlabelled"), base._listed(forge)), ([], []))
        self.assertEqual((payload["walk"]["stopped"], payload["walk"]["held_at"]), ("held", repos[0]))

        forge = CombinedForge(issues=forge.issues)
        payload, _ = self.walk(forge, repos, stuck=True, stuck_after=repos[12])
        self.assertEqual(sorted(forge.named("issues-labelled")), [repos[13:26], repos[26:]])
        self.assertEqual([payload["repository"] for payload in forge.payloads("issue-update")], [repos[29]])
        self.assertEqual(payload["walk"]["stuck"], {"done": True})

    def test_a_rate_limit_at_the_first_request_keeps_the_place_the_run_was_handed(self):
        repos = gitlab(3)
        for after in ("", repos[0]):
            with self.subTest(after=after):
                forge = CombinedForge(refuse_shape={"issues-labelled": "FORGE_RATE_LIMITED"})
                payload, _ = self.walk(forge, repos, stuck=True, stuck_after=after)
                self.assertEqual(payload["walk"]["stuck"], {"done": False, "after": after})

    def test_a_rate_limit_while_escalating_stops_the_check_in_front_of_that_set(self):
        repos = gitlab(2)
        forge = CombinedForge(issues={repos[0]: [self.stale()]}, refuse={"issue-comment": "FORGE_RATE_LIMITED"})
        payload, _ = self.walk(forge, repos, stuck=True)
        self.assertEqual(payload["walk"]["stuck"], {"done": False, "after": ""})
        self.assertEqual(forge.named("issues-unlabelled"), [])

    def test_the_check_stops_at_its_share_of_the_run_and_the_walk_still_runs(self):
        repos = gitlab(40)
        clock = base._Clock()

        class Slow(CombinedForge):
            def __call__(self, verb, payload, job=""):
                if verb == resolver.BATCH_VERB and payload["shape"] == "issues-labelled":
                    clock.now += 60
                return super().__call__(verb, payload, job)

        forge = Slow()
        with mock.patch.object(resolver, "POLL_REPOS_AT_A_TIME", 1):
            payload, _ = self.walk(forge, repos, stuck=True, run_seconds=480, clock=clock)
        # A quarter of 480 seconds: two requests of 60 seconds each, and no third.
        self.assertEqual(resolver.POLL_STUCK_RUN_SHARE, 0.25)
        self.assertEqual(forge.named("issues-labelled"), [repos[:13], repos[13:26]])
        self.assertEqual(payload["walk"]["stuck"], {"done": False, "after": repos[25]})
        self.assertEqual((payload["walk"]["combined"], payload["walk"]["stopped"]), (40, ""))

    def test_the_check_passes_a_forge_with_no_combined_request(self):
        # Every visit of such a repository sweeps it, as it always has: the check adds no call.
        repos = base._repos(3)
        forge = CombinedForge(issues={"org/r01": [self.stale()]})
        with mock.patch.object(vcs_client, "call", forge):
            resolver._combined_begin(repos, True)
            self.assertEqual(resolver._stuck_visit(tuple(repos), True)[0], resolver._VISIT_LISTED)
            # The one request found the forge has no combined request; a second set asks nothing.
            self.assertEqual(resolver._stuck_visit(tuple(repos), True)[0], resolver._VISIT_LISTED)
            resolver._combined_begin([], False)
        self.assertEqual((forge.calls, forge.shapes()), ([], ["issues-labelled"]))

    def test_a_refused_request_of_the_check_sweeps_its_repositories_one_by_one(self):
        # 40 repositories, and a run that reaches 5 of them: the stale claim is in one the walk
        # does not reach, so only the check can release it in this run.
        repos = gitlab(40)
        clock = base._Clock()

        class Slow(CombinedForge):
            def __call__(self, verb, payload, job=""):
                # 100 seconds a listing of the walk: under the wait for one visit, and five of
                # them pass the run's 480 seconds.
                if verb == "issue-list" and not payload.get("labels"):
                    clock.now += 100
                return super().__call__(verb, payload, job)

        class Short(Slow):
            """An answer that is not one entry for each name, in place of a refusal."""

            def __call__(self, verb, payload, job=""):
                answer = super().__call__(verb, payload, job)
                if verb == resolver.BATCH_VERB and payload["shape"] == "issues-labelled":
                    answer["repositories"] = answer["repositories"][1:]
                return answer

        for refusal in ("FORGE_CALL_FAILED", None, "an answer one entry short"):
            with self.subTest(refusal=refusal):
                clock.now = 0
                if refusal == "an answer one entry short":
                    forge = Short(issues={repos[39]: [self.stale()]})
                else:
                    forge = Slow(issues={repos[39]: [self.stale()]}, refuse_shape={"issues-labelled": refusal})
                # One visit at a time, so the clock is moved by one thread and no visit is left
                # running into the next test.
                with mock.patch.object(resolver, "POLL_REPOS_AT_A_TIME", 1):
                    payload, _ = self.walk(forge, repos, stuck=True, run_seconds=480, clock=clock)
                self.assertEqual(payload["walk"]["stuck"], {"done": True})
                self.assertEqual([update["repository"] for update in forge.payloads("issue-update")], [repos[39]])
                self.assertEqual(forge.issues[repos[39]][0]["labels"], [resolver.ESCALATION_NEEDED])
                # The check swept all 40 with the stale sweep's listing; the walk stopped on time.
                swept = [listing["repository"] for listing in forge.payloads("issue-list") if listing.get("labels")]
                self.assertEqual(sorted(set(swept) & set(repos)), repos)
                self.assertEqual(payload["walk"]["seen"], 5)
                # The forge takes no combined request of the walk in this run either.
                self.assertEqual(forge.named("issues-unlabelled"), [])

    def test_a_request_still_in_flight_when_the_check_ended_escalates_nothing(self):
        repos = gitlab(1)
        forge = CombinedForge(issues={repos[0]: [self.stale()]})
        with mock.patch.object(vcs_client, "call", forge):
            resolver._combined_begin(repos, True)
            resolver._stuck_ended.set()
            self.assertEqual(resolver._stuck_visit(tuple(repos), True)[0], resolver._VISIT_LISTED)
            self.assertEqual(forge.calls, [])
            resolver._stuck_ended.clear()
            self.assertEqual(resolver._stuck_visit(tuple(repos), True)[0], resolver._VISIT_LISTED)
            self.assertEqual(forge.verbs(), ["issue-comment", "issue-update"])

    def test_the_place_kept_passes_no_repository_of_a_set_that_was_not_done(self):
        # Names with no host sort on both sides of the hosted ones and share one set.
        repos = ["aaa/x"] + gitlab(2) + ["zzz/y"]
        forge = CombinedForge(combined=(GITLAB, "aaa", "zzz"), refuse_shape={"issues-labelled": "FORGE_RATE_LIMITED"}, refuse_host=GITLAB)
        with mock.patch.object(resolver, "POLL_REPOS_AT_A_TIME", 1):
            payload, _ = self.walk(forge, repos, stuck=True)
        self.assertEqual(forge.named("issues-labelled"), [["aaa/x", "zzz/y"], gitlab(2)])
        self.assertEqual(payload["walk"]["stuck"], {"done": False, "after": "aaa/x"})


class CombinedConstantsTest(unittest.TestCase):
    def test_the_copied_names_are_the_broker_s(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
        import providers.base as provider_base
        import vcs_broker
        from providers.gitlab import forge as gitlab_forge

        self.assertEqual(resolver.BATCH_VERB, provider_base.BATCH_VERB)
        self.assertEqual(resolver.BATCH_UNLABELLED, provider_base.BATCH_ISSUES_UNLABELLED)
        self.assertEqual(resolver.BATCH_LABELLED, provider_base.BATCH_ISSUES_LABELLED)
        self.assertEqual(resolver.BATCH_EXCLUDE_LABELS_FIELD, provider_base.BATCH_EXCLUDE_LABELS_FIELD)
        self.assertEqual(resolver.BATCH_COMBINED_FIELD, provider_base.BATCH_COMBINED)
        self.assertEqual(resolver.BATCH_COMBINED_ONLY, provider_base.BATCH_COMBINED_ONLY)
        self.assertEqual(resolver.BATCH_REPOSITORIES_FIELD, vcs_broker.BATCH_REPOSITORIES_FIELD)
        self.assertEqual(resolver.BATCH_REPOSITORIES_FIELD, vcs_client.BATCH_REPOSITORIES_FIELD)
        self.assertEqual(resolver.BATCH_ISSUES_FIELD, provider_base.BATCH_ROWS_KEY[provider_base.BATCH_ISSUES_UNLABELLED])
        self.assertLessEqual(len(resolver.SKIP_LABELS), provider_base.BATCH_EXCLUDE_LABELS_MAX)
        self.assertLessEqual(resolver.POLL_STUCK_ROWS, provider_base.BATCH_ROWS_MAX)
        # One request is one combined request of the forge, for either shape.
        for shape in (resolver.BATCH_UNLABELLED, resolver.BATCH_LABELLED):
            self.assertEqual(resolver.POLL_BATCH_REPOS, gitlab_forge.BATCH_SIZES[shape])
        # The query the broker validates takes what the poll sends.
        for shape, fields in (
            (resolver.BATCH_UNLABELLED, {"excludeLabels": resolver.SKIP_LABELS, "rows": resolver.POLL_BATCH_ROWS}),
            (resolver.BATCH_LABELLED, {"label": resolver.IN_PROGRESS, "rows": resolver.POLL_STUCK_ROWS}),
        ):
            query = provider_base.batch_query({"shape": shape, **fields})
            self.assertEqual(query["shape"], shape)
        self.assertTrue(provider_base.batch_combined_only({"combined": resolver.BATCH_COMBINED_ONLY}))
        # The refusals the fallback tests name are the broker's own codes.
        self.assertEqual(provider_base.BATCH_FILTER_UNSUPPORTED_CODE, "FORGE_FILTER_UNSUPPORTED")
        self.assertEqual(resolver.RATE_LIMITED, "FORGE_RATE_LIMITED")

    def test_the_forge_of_a_name_is_its_host_and_no_host_is_one_forge(self):
        self.assertEqual(resolver._forge_key("GitLab.example.com/Acme/sub/infra"), "gitlab.example.com")
        self.assertEqual(resolver._forge_key("ghe.example.com/acme/infra"), "ghe.example.com")
        self.assertEqual(resolver._forge_key("acme/infra"), "")
        self.assertEqual(resolver._forge_key("other/infra"), "")

    def test_the_parser_takes_the_arguments_and_leaves_them_out_when_absent(self):
        seen = []
        argv = ["resolver.py", "poll", "--walk", "--run-seconds", "480", "--combined", "--stuck", "--stuck-after=--walk"]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(
            resolver.sandbox_exec, "sandbox_enabled", return_value=False
        ), mock.patch.object(resolver, "handle_poll", seen.append):
            resolver.main()
        self.assertEqual((seen[0].combined, seen[0].stuck, seen[0].stuck_after), (True, True, "--walk"))
        with mock.patch.object(sys, "argv", argv[:5]), mock.patch.object(
            resolver.sandbox_exec, "sandbox_enabled", return_value=False
        ), mock.patch.object(resolver, "handle_poll", seen.append):
            resolver.main()
        self.assertFalse({"combined", "stuck", "stuck_after"} & set(vars(seen[1])))


if __name__ == "__main__":
    unittest.main()
