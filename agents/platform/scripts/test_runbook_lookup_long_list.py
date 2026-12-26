#!/usr/bin/env python3
"""What `runbook_lookup.py` prints after searching a long repository list.

Up to `FULL_LIST_MOST` repositories the JSON is what it was, byte for byte:
the digests below were taken from what the code printed before the count
existed, for the same fake repositories. Over it, every `searched_repos` row
that needs attention is still printed, the quiet rows are counted, and
`--all-repositories` prints the old answer whole.

The broker is faked at `_snapshot_repo_runbooks`, one answer per repository,
so the lookup and the command line between it and the printed text both run.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import random
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
DECISION_MEMORY_DIR = SCRIPT_DIR.parent / "skills" / "decision-memory" / "scripts"
for directory in (SCRIPT_DIR, DECISION_MEMORY_DIR):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

import runbook_lookup  # noqa: E402

AS_OF = "2026-12-01"


def names(count):
    return [f"acme-platform/service-{index:04d}" for index in range(count)]


@contextlib.contextmanager
def fake_repositories(module, count, unread=(), part_failed=(), context=()):
    """`count` registered repositories: `unread` fail whole, `part_failed` fail one path."""
    repos = names(count)
    unread, part_failed, context = set(unread), set(part_failed), set(context)
    configured = [
        {
            "repo": repo,
            "ref": "curated" if index in context else None,
            "role": module.ROLE_CONTEXT if index in context else module.ROLE_MANAGED,
        }
        for index, repo in enumerate(repos)
    ]

    def snapshot(repo_slug, ref, role, now_utc):
        index = repos.index(repo_slug)
        sha = f"{index:040x}"
        if index in unread:
            return [], "", [f"{repo_slug}: FORGE_NOT_FOUND: the forge answered 404"], False
        if index in part_failed:
            return [], sha, [f"{repo_slug} (knowledge): SNAPSHOT_TOO_LARGE: over the ceiling"], True
        return [], sha, [], True

    with (
        mock.patch.object(module, "_discover_configured_repos", lambda: (configured, [])),
        mock.patch.object(module, "_snapshot_repo_runbooks", snapshot),
    ):
        yield repos


def lookup(module, count, unread=(), part_failed=(), context=(), flags=()):
    """Run the command line over fake repositories; returns what it printed."""
    out = io.StringIO()
    with fake_repositories(module, count, unread, part_failed, context), contextlib.redirect_stdout(out):
        code = module.main(["--query", "checkout pdb", "--as-of", AS_OF, *flags])
    assert code == 0, code
    return out.getvalue()


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# (count, unread, part_failed, context) -> (bytes, sha256) of what the code
# printed before the count existed.
BEFORE = {
    "quiet-1": ((1, (), (), ()), (394, "cd8e0a6dca8e2458f884096846e31f620922983d68f048888b9d8f5e6b8d21b5")),
    "quiet-50": ((50, (), (), ()), (9508, "d46c8d3bcfe88f11f8bcdb972cd760f5e39b1759014d183e6852893556f4543d")),
    "mixed-50": ((50, (3, 17), (5,), (40, 41)), (9674, "c3c517ea8cf45cfae4986349467ea11365a553d2e48328223cfe56213e7fe325")),
    "all-unread-50": ((50, tuple(range(50)), (), ()), (11364, "400fcd9cca3fd127e4cc8c007319f92fd3e2278c4b0ed48f77eed3be886c0935")),
    "quiet-51": ((51, (), (), ()), (9694, "f2edb3c94f5f020a448cc43acb32246627918016f625b310b491d70e3b11bc5e")),
    "mixed-2000": ((2000, (3, 1017), (5,), (1940, 1941)), (372374, "2c0d9b50f10ff600589d0fb4bf93c97cc4b2514eb3681a1b1061ba46f7d00abe")),
}


class ShortListIsUnchanged(unittest.TestCase):
    def test_fifty_or_fewer_print_the_answer_they_always_did(self):
        for name in ("quiet-1", "quiet-50", "mixed-50", "all-unread-50"):
            (count, unread, part_failed, context), (size, sha) = BEFORE[name]
            with self.subTest(name):
                text = lookup(runbook_lookup, count, unread, part_failed, context)
                self.assertEqual((len(text.encode("utf-8")), digest(text)), (size, sha))

    def test_the_limit_is_fifty(self):
        self.assertEqual(runbook_lookup.FULL_LIST_MOST, 50)

    def test_the_library_answer_keeps_every_row(self):
        # `lookup_runbooks` is what other code calls; only the printed text is shortened.
        with fake_repositories(runbook_lookup, 2000):
            result = runbook_lookup.lookup_runbooks(query="checkout pdb", as_of=AS_OF)
        self.assertEqual(len(result["searched_repos"]), 2000)
        self.assertNotIn("searched_repos_summary", result)


class LongListWithTheFlagIsUnchanged(unittest.TestCase):
    def test_all_repositories_prints_the_answer_as_before(self):
        for name in ("quiet-51", "mixed-2000"):
            (count, unread, part_failed, context), (size, sha) = BEFORE[name]
            with self.subTest(name):
                text = lookup(runbook_lookup, count, unread, part_failed, context, flags=("--all-repositories",))
                self.assertEqual((len(text.encode("utf-8")), digest(text)), (size, sha))


class LongListKeepsWhatNeedsAttention(unittest.TestCase):
    def test_every_row_that_needs_attention_is_printed_and_the_quiet_are_counted(self):
        rng = random.Random(9930)
        for count in (51, 749, 2000):
            for _ in range(5):
                indexes = list(range(count))
                rng.shuffle(indexes)
                most = count if rng.random() < 0.3 else 12
                unread = set(indexes[: rng.randint(0, most)])
                rest = [index for index in indexes if index not in unread]
                part_failed = set(rest[: rng.randint(0, min(len(rest), 8))])
                attention = unread | part_failed
                with self.subTest(count=count, unread=len(unread), part_failed=len(part_failed)):
                    payload = json.loads(lookup(runbook_lookup, count, unread, part_failed))
                    repos = names(count)
                    self.assertEqual(
                        [row["repo"] for row in payload["searched_repos"]],
                        [repos[index] for index in sorted(attention)],
                    )
                    for row in payload["searched_repos"]:
                        self.assertEqual(set(row), {"repo", "role", "ref", "sha", "runbooks_scanned"})
                    summary = payload["searched_repos_summary"]
                    self.assertEqual(
                        (summary["searched"], summary["need_attention"], summary["quiet"]),
                        (count, len(attention), count - len(attention)),
                    )
                    self.assertEqual(len(payload["warnings"]), len(attention))

    def test_a_repository_named_in_any_warning_keeps_its_row(self):
        # A warning the registry wrote, in words this code does not parse.
        result = {
            "status": "no_match",
            "searched_repos": [{"repo": repo, "role": "managed", "ref": None, "sha": "abc1234", "runbooks_scanned": 0} for repo in names(60)],
            "matches": [],
            "stale": [],
            "warnings": ["the pin of github.com/acme-platform/service-0007 moved during the read"],
        }
        shown = runbook_lookup.summarize_searched_repos(result)
        self.assertEqual([row["repo"] for row in shown["searched_repos"]], ["acme-platform/service-0007"])
        self.assertEqual(shown["searched_repos_summary"]["quiet"], 59)
        self.assertEqual(len(result["searched_repos"]), 60)

    def test_a_row_with_no_revision_keeps_its_place_without_a_warning(self):
        rows = [{"repo": repo, "role": "managed", "ref": None, "sha": "abc1234", "runbooks_scanned": 0} for repo in names(60)]
        rows[11]["sha"] = ""
        shown = runbook_lookup.summarize_searched_repos({"searched_repos": rows, "warnings": []})
        self.assertEqual([row["repo"] for row in shown["searched_repos"]], ["acme-platform/service-0011"])
        self.assertEqual(shown["searched_repos_summary"]["need_attention"], 1)

    def test_a_row_this_code_cannot_read_keeps_its_place(self):
        rows = [{"repo": repo, "sha": "abc1234"} for repo in names(60)]
        rows[4] = "not a row"
        rows[9] = {"repo": "", "sha": "abc1234"}
        shown = runbook_lookup.summarize_searched_repos({"searched_repos": rows, "warnings": []})
        self.assertEqual(shown["searched_repos"], ["not a row", {"repo": "", "sha": "abc1234"}])

    def test_the_count_line(self):
        payload = json.loads(lookup(runbook_lookup, 2000, range(100), range(100, 120)))
        self.assertEqual(
            payload["searched_repos_summary"]["line"],
            "2,000 repositories searched, 120 need attention; 1,880 repositories searched and quiet; "
            "every repository that needs attention (read without a revision, or named in a warning) "
            "has its row in searched_repos; the quiet ones are counted, not listed. Run again with "
            "--all-repositories for every row",
        )

    def test_a_count_of_one_reads_as_one(self):
        line = json.loads(lookup(runbook_lookup, 51, (3,)))["searched_repos_summary"]["line"]
        self.assertTrue(line.startswith("51 repositories searched, 1 needs attention; 50 repositories searched and quiet; "), line)
        line = json.loads(lookup(runbook_lookup, 51, range(50)))["searched_repos_summary"]["line"]
        self.assertTrue(line.startswith("51 repositories searched, 50 need attention; 1 repository searched and quiet; "), line)

    def test_the_summary_follows_the_rows_it_counts(self):
        payload = json.loads(lookup(runbook_lookup, 51))
        keys = list(payload)
        self.assertEqual(keys[keys.index("searched_repos") + 1], "searched_repos_summary")
        self.assertEqual(payload["searched_repos"], [])

    def test_the_answer_stays_small_when_few_need_attention(self):
        for count in (749, 1000, 2000):
            with self.subTest(count=count):
                self.assertLess(len(lookup(runbook_lookup, count).encode("utf-8")), 900)
                self.assertLess(len(lookup(runbook_lookup, count, (3, 17), (5,)).encode("utf-8")), 2000)

    def test_markdown_is_unchanged(self):
        out = io.StringIO()
        with fake_repositories(runbook_lookup, 2000, (3,)), contextlib.redirect_stdout(out):
            runbook_lookup.main(["--query", "checkout pdb", "--as-of", AS_OF, "--markdown"])
        self.assertEqual(
            out.getvalue(),
            "No matching curated team runbook found.\n\n### Warnings\n\n"
            "- acme-platform/service-0003: FORGE_NOT_FOUND: the forge answered 404\n",
        )


class DecisionMemoryRunbookCommand(unittest.TestCase):
    def run_command(self, count, unread=(), flags=()):
        import decision_memory

        out = io.StringIO()
        with fake_repositories(runbook_lookup, count, unread), contextlib.redirect_stdout(out):
            code = decision_memory.main(["runbook", "--query", "checkout pdb", "--as-of", AS_OF, *flags])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_a_long_list_is_counted_there_too(self):
        payload = self.run_command(749, unread=(3, 17))
        self.assertEqual(
            [row["repo"] for row in payload["searched_repos"]],
            ["acme-platform/service-0003", "acme-platform/service-0017"],
        )
        self.assertEqual(payload["searched_repos_summary"]["quiet"], 747)
        self.assertIn("markdown", payload)

    def test_the_flag_prints_every_row_there_too(self):
        payload = self.run_command(749, unread=(3, 17), flags=("--all-repositories",))
        self.assertEqual(len(payload["searched_repos"]), 749)
        self.assertNotIn("searched_repos_summary", payload)

    def test_a_short_list_is_unchanged_there(self):
        payload = self.run_command(50, unread=(3,))
        self.assertEqual(len(payload["searched_repos"]), 50)
        self.assertNotIn("searched_repos_summary", payload)


if __name__ == "__main__":
    unittest.main()
