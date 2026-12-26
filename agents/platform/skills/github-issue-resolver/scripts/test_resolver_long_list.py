#!/usr/bin/env python3
"""What a plain `resolver.py poll` prints over a long repository list.

Run: python3 -m unittest agents/platform/skills/github-issue-resolver/scripts/test_resolver_long_list.py

Up to `FULL_LIST_MOST` repositories the answer is what it was, byte for byte:
the digests below were taken from the answer the code printed before the
count existed, for the same fake repositories. Over it, every repository that
needs attention is still named, the quiet ones are counted, and
`--all-repositories` prints the old answer whole. The walking poll, which
the gate's program reads, is the old answer at any size.

The forge is faked at `_visit_together`, one answer per repository, so the
whole of `handle_poll` between the repository list and the printed line runs.
"""

import argparse
import contextlib
import hashlib
import importlib
import io
import json
import random
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.absolute()))
resolver = importlib.import_module("resolver")

REFUSAL = ("FORGE_NOT_FOUND", "the forge answered 404 for this repository")


def names(count):
    return [f"acme-platform/service-{index:04d}" for index in range(count)]


def found_issue(number=7):
    return {
        "number": number,
        "title": "pods crashlooping",
        "state": "open",
        "author": "reporter",
        "labels": [],
        "assignees": [],
        "url": f"https://forge.invalid/issues/{number}",
        "created": "2026-08-01T00:00:00Z",
        "updated": "2026-08-01T00:00:00Z",
        "body": "the checkout pods restart",
    }


def poll(module, count, refused=(), untracked=(), issue_at=None, flags=()):
    """Run `poll` over `count` fake repositories; returns (stdout, exit code)."""
    repos = names(count)
    refused, untracked = set(refused), set(untracked)

    def visit_together(together, walking, visit_by=None):
        answers = []
        for repo in together:
            index = repos.index(repo)
            if index in refused:
                answers.append((module._VISIT_REFUSED, REFUSAL))
            elif index in untracked:
                answers.append((module._VISIT_UNTRACKED, None))
            elif index == issue_at:
                answers.append((module._VISIT_LISTED, [found_issue()]))
            else:
                answers.append((module._VISIT_LISTED, []))
        return answers

    args = argparse.Namespace(**{flag: True for flag in flags})
    out = io.StringIO()
    code = 0
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(module, "get_managed_repos", lambda: list(repos)))
        stack.enter_context(mock.patch.object(module, "_visit_together", visit_together))
        stack.enter_context(mock.patch.object(module, "_fetch_comments", lambda repo, number: ([], False)))
        stack.enter_context(contextlib.redirect_stdout(out))
        try:
            module.handle_poll(args)
        except SystemExit as leaving:
            code = leaving.code
    return out.getvalue(), code


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# (count, refused, untracked, issue_at) -> (bytes, sha256) of the answer the
# code printed before the count existed.
BEFORE = {
    "quiet-1": ((1, (), (), None), (98, "e450dbb13d02408a7ccd4aec70e52d7c36b22e3f9d7f1951b75d4417bd7ba866")),
    "quiet-50": ((50, (), (), None), (1568, "3aa7fcbccd9de033aa6b07c9cd4fd0900f96c339175fda6169e6b8e2fea73b81")),
    "mixed-50": ((50, (3, 17), (5, 6, 40), None), (1737, "9df424ba899f1b8196006a9a9a641b8a3a5b225d2b7251ae47356f9be5a91b8a")),
    "found-50": ((50, (3,), (5,), 20), (518, "037dd70fc809b6a823e184e9cb7f942034376c6ee18dcc88ba6b806c0c72ff91")),
    "all-refused-50": ((50, tuple(range(50)), (), None), (7903, "93fb8c52bf42d224d279630ada1b1f072adb68897b0527311185672b13d76a75")),
    "quiet-51": ((51, (), (), None), (1598, "8c39094233d1da41342981e2f50e350c61769fc4cacee9e7a1b4400a8c592f90")),
    "mixed-2000": ((2000, (3, 1017), (5, 6, 1940), None), (60237, "aafdd0140e81e048ce4e79c6c35985411a0a913a7152729f3931308c799b250c")),
    "found-2000": ((2000, (3,), (5,), 1200), (518, "8733c7b77c935e5bb7146195f38cd7aa8bbb2905c3f0619ed8b358ff16c7474d")),
}


class ShortListIsUnchanged(unittest.TestCase):
    def test_fifty_or_fewer_print_the_answer_they_always_did(self):
        for name in ("quiet-1", "quiet-50", "mixed-50", "found-50", "all-refused-50"):
            (count, refused, untracked, issue_at), (size, sha) = BEFORE[name]
            with self.subTest(name):
                text, _ = poll(resolver, count, refused, untracked, issue_at)
                self.assertEqual((len(text.encode("utf-8")), digest(text)), (size, sha))

    def test_the_limit_is_fifty(self):
        self.assertEqual(resolver.FULL_LIST_MOST, 50)


class LongListWithTheFlagIsUnchanged(unittest.TestCase):
    def test_all_repositories_prints_the_answer_as_before(self):
        for name in ("quiet-51", "mixed-2000", "found-2000"):
            (count, refused, untracked, issue_at), (size, sha) = BEFORE[name]
            with self.subTest(name):
                text, _ = poll(resolver, count, refused, untracked, issue_at, flags=("all_repositories",))
                self.assertEqual((len(text.encode("utf-8")), digest(text)), (size, sha))

    def test_the_flag_is_an_argument_of_poll(self):
        seen = []
        with (
            mock.patch.object(sys, "argv", ["resolver.py", "poll", "--all-repositories"]),
            mock.patch.object(resolver.sandbox_exec, "sandbox_enabled", lambda: False),
            mock.patch.object(resolver, "handle_poll", seen.append),
        ):
            resolver.main()
        self.assertTrue(seen[0].all_repositories)

    def test_a_walking_poll_keeps_every_name(self):
        # The gate's program reads this one; its answer does not change shape.
        # Through `poll --walk` itself, so the walk's exemption in `_poll` is what is held.
        repos = names(60)
        text, code = poll(resolver, 60, (), (5, 6), None, flags=("walk",))
        payload = json.loads(text)
        self.assertEqual(code, 0)
        self.assertEqual(payload["managed_repos"], repos)
        self.assertEqual(payload["untracked_repos"], [repos[5], repos[6]])
        self.assertIn("walk", payload)
        self.assertNotIn("repository_summary", payload)


class LongListNamesWhatNeedsAttention(unittest.TestCase):
    def test_every_refused_repository_is_named_and_the_quiet_are_counted(self):
        rng = random.Random(9930)
        for count in (51, 749, 2000):
            for _ in range(6):
                indexes = list(range(count))
                rng.shuffle(indexes)
                # Never all of them: that is the fault answer, tested below.
                refused = set(indexes[: rng.randint(0, count - 1)]) if rng.random() < 0.5 else set(indexes[: rng.randint(0, 9)])
                rest = [index for index in indexes if index not in refused]
                untracked = set(rest[: rng.randint(0, min(len(rest) - 1, 40))])
                with self.subTest(count=count, refused=len(refused), untracked=len(untracked)):
                    text, code = poll(resolver, count, refused, untracked)
                    payload = json.loads(text)
                    repos = names(count)
                    self.assertEqual((payload["status"], code), ("NO_ISSUES", 0))
                    self.assertEqual(payload["unreachable_repos"], [repos[i] for i in sorted(refused)])
                    self.assertNotIn("managed_repos", payload)
                    self.assertNotIn("untracked_repos", payload)
                    summary = payload["repository_summary"]
                    self.assertEqual(
                        (summary["checked"], summary["need_attention"], summary["quiet"], summary["untracked"]),
                        (count, len(refused), count - len(refused), len(untracked)),
                    )
                    for index in range(count):
                        self.assertEqual(f'"{repos[index]}"' in text, index in refused, repos[index])

    def test_the_repository_of_the_issue_found_is_named(self):
        rng = random.Random(749)
        for count in (51, 749, 2000):
            refused = set(rng.sample(range(count), 5))
            issue_at = next(index for index in range(count - 1, -1, -1) if index not in refused)
            text, _ = poll(resolver, count, refused, (0,) if 0 not in refused else (), issue_at)
            payload = json.loads(text)
            repos = names(count)
            with self.subTest(count=count):
                self.assertEqual((payload["status"], payload["repository"]), ("FOUND", repos[issue_at]))
                self.assertEqual(payload["unreachable_repos"], [repos[i] for i in sorted(refused)])
                summary = payload["repository_summary"]
                self.assertEqual(summary["need_attention"], 6)
                # The others answered; some may hold issues too, so none is called quiet.
                self.assertEqual(summary["not_named"], count - 6)
                self.assertNotIn("quiet", summary)
                self.assertNotIn("quiet", summary["line"])
                self.assertNotIn("untracked_repos", payload)

    def test_the_line_of_the_answer_that_found_an_issue(self):
        text, _ = poll(resolver, 2000, (3, 17), (5, 6, 9), 1200)
        self.assertEqual(
            json.loads(text)["repository_summary"]["line"],
            "2,000 repositories checked, 3 are named in this answer: the repository of the issue chosen "
            "and every unreachable one; the other 1,997 answered and are not named; some may hold other "
            "open issues, which a later poll picks up; 3 of them have no issue tracker or no labels; "
            "`poll --all-repositories` names the ones with no issue tracker or no labels",
        )
        text, _ = poll(resolver, 51, (), (), 20)
        self.assertEqual(
            json.loads(text)["repository_summary"]["line"],
            "51 repositories checked, 1 is named in this answer: the repository of the issue chosen; "
            "the other 50 answered and are not named; some may hold other open issues, which a later "
            "poll picks up",
        )

    def test_the_found_answer_with_no_other_repository_answering_says_nothing_of_the_others(self):
        text, _ = poll(resolver, 51, range(50), (), 50)
        summary = json.loads(text)["repository_summary"]
        self.assertEqual((summary["need_attention"], summary["not_named"]), (51, 0))
        self.assertEqual(
            summary["line"],
            "51 repositories checked, 51 are named in this answer: the repository of the issue chosen "
            "and every unreachable one",
        )

    def test_a_count_of_one_reads_as_one(self):
        text, _ = poll(resolver, 51, range(1, 51))
        self.assertTrue(
            json.loads(text)["repository_summary"]["line"].startswith(
                "51 repositories checked, 50 need attention; 1 repository checked and quiet; every"
            )
        )
        text, _ = poll(resolver, 51, (3,), (5,))
        self.assertTrue(
            json.loads(text)["repository_summary"]["line"].startswith(
                "51 repositories checked, 1 needs attention; 50 repositories checked and quiet; "
                "1 of them has no issue tracker or no labels; every"
            )
        )

    def test_when_every_repository_refused_every_one_is_named(self):
        text, code = poll(resolver, 2000, range(2000))
        payload = json.loads(text)
        self.assertEqual((payload["status"], code), ("ERROR", 1))
        self.assertEqual(payload["unreachable_repos"], names(2000))
        self.assertEqual(sorted(payload["refusals"]), names(2000))
        self.assertEqual(payload["repository_summary"]["need_attention"], 2000)
        self.assertEqual(payload["repository_summary"]["quiet"], 0)

    def test_the_count_line(self):
        text, _ = poll(resolver, 2000, range(120), range(120, 130))
        self.assertEqual(
            json.loads(text)["repository_summary"]["line"],
            "2,000 repositories checked, 120 need attention; 1,880 repositories checked and quiet; "
            "10 of them have no issue tracker or no labels; every repository that needs attention is "
            "named in this answer; the quiet ones are counted, not named. Run `poll --all-repositories` "
            "for every name",
        )
        text, _ = poll(resolver, 51)
        self.assertEqual(
            json.loads(text)["repository_summary"]["line"],
            "51 repositories checked, 0 need attention; 51 repositories checked and quiet; every "
            "repository that needs attention is named in this answer; the quiet ones are counted, not "
            "named. Run `poll --all-repositories` for every name",
        )

    def test_the_answer_stays_small_when_few_need_attention(self):
        for count in (749, 1000, 2000):
            with self.subTest(count=count):
                quiet, _ = poll(resolver, count)
                few, _ = poll(resolver, count, (3, 17, 400), (5,))
                self.assertLess(len(quiet.encode("utf-8")), 600)
                self.assertLess(len(few.encode("utf-8")), 800)


if __name__ == "__main__":
    unittest.main()
