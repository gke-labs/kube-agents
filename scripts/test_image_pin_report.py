#!/usr/bin/env python3
"""Unit tests for the image pin report.

Run: cd scripts && python3 -m unittest test_image_pin_report

Nothing reaches the network: the report gets a registry that answers from a
dict, and the registry client gets an opener that answers from a list. The age
of a pin is read with git from a small repository that each test builds. The
workflow file is read as YAML, because a wrong trigger or permission shows only
on a runner.
"""

import contextlib
import datetime
import email.message
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import yaml

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import image_pin_report as report

REPO_ROOT = _HERE.parent
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "image-pin-report.yml"
CADENCE_DOC = REPO_ROOT / "docs" / "pull-request-workflow.md"
DAY = 86400
T0 = 1_780_000_000
NOW = datetime.datetime.fromtimestamp(T0 + 100 * DAY, tz=datetime.timezone.utc)
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
# The identity and the signing switch go on the command line, so that the test
# commits need no git configuration of the host and change none.
GIT_IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false")


def inventory(*entries):
    return json.dumps({"images": list(entries)}, indent=2) + "\n"


def entry(name, tag, origin="third-party", repository=None):
    return {"name": name, "origin": origin, "repository": repository or f"reg.example/{name}", "tag": tag}


def environ_without_git():
    """The environment with no GIT_* variable: a GIT_DIR of the host (a hook, a
    rebase step) would send each git command of a test to the host's repository."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


class GitRepo:
    """A repository whose commits carry the times that a test gives them."""

    def __init__(self, root):
        self.root = Path(root)
        self.git("init", "-q", "-b", "main")

    def git(self, *args, at=None):
        env = environ_without_git()
        if at is not None:
            env.update(GIT_AUTHOR_DATE=f"@{at} +0000", GIT_COMMITTER_DATE=f"@{at} +0000")
        subprocess.run(["git", *GIT_IDENTITY, *args], cwd=self.root, env=env, check=True, capture_output=True)

    def commit(self, files, at):
        for name, text in files.items():
            (self.root / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change", at=at)


class GitRepoCase(unittest.TestCase):
    """A test with a repository in a temporary folder, and no GIT_* variable for the code under test."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, environ_without_git(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = GitRepo(tmp.name)


class FakeRegistry:
    """Tag lists and digests from dicts. A value that is an exception is raised. Each call is recorded."""

    def __init__(self, tags=None, digests=None):
        self._tags, self._digests, self.calls = tags or {}, digests or {}, []

    def _answer(self, table, key):
        answer = table[key]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def tags(self, repository):
        self.calls.append(("tags", repository))
        return self._answer(self._tags, repository)

    def digest(self, repository, tag):
        self.calls.append(("digest", repository))
        return self._answer(self._digests, (repository, tag))


class NewerTagsTest(unittest.TestCase):
    def test_a_newer_patch_and_a_newer_line_are_told_apart(self):
        tags = ["v1.108.6", "v1.108.18", "v1.108.9", "v1.112.1", "v1.109.0", "v1.107.9"]
        self.assertEqual(report.newer_tags("v1.108.6", tags), ("v1.108.18", "v1.112.1"))

    def test_numbers_compare_as_numbers(self):
        self.assertEqual(report.newer_tags("1.9.9", ["1.9.10", "1.10.0"]), ("1.9.10", "1.10.0"))

    def test_a_tag_of_another_form_is_not_compared(self):
        # Another suffix, another prefix, a pre-release, another count of numbers.
        tags = ["v1.108.18-lts", "1.108.18", "v1.108.18-rc1", "v1.108.18.dev1", "v1.109", "v2", "latest"]
        self.assertEqual(report.newer_tags("v1.108.6", tags), (None, None))

    def test_the_suffix_of_the_pin_is_kept(self):
        tags = ["0.8.7-pg15", "0.8.8-pg15", "0.8.9-pg16", "0.8.9", "0.9.0-pg15"]
        self.assertEqual(report.newer_tags("0.8.7-pg15", tags), ("0.8.8-pg15", "0.9.0-pg15"))

    def test_a_tag_with_one_or_two_numbers_names_a_line(self):
        self.assertEqual(report.newer_tags("3.14-slim", ["3.15-slim", "3.13-slim"]), (None, "3.15-slim"))
        self.assertEqual(report.newer_tags("24-slim", ["26-slim", "22-slim"]), (None, "26-slim"))

    def test_the_newest_pin_and_a_pin_with_no_version_have_nothing_newer(self):
        self.assertEqual(report.newer_tags("v1.21.3", ["v1.21.3", "v1.21.2", "v1.20.9"]), (None, None))
        self.assertEqual(report.newer_tags("nonroot", ["nonroot", "latest", "1.2.3"]), (None, None))


class LoadPinsTest(unittest.TestCase):
    def load(self, inventory_text, tags_env=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "images.json").write_text(inventory_text, encoding="utf-8")
            if tags_env is not None:
                (root / "tags.env").write_text(tags_env, encoding="utf-8")
            return report.load_pins(root), inventory_text.splitlines()

    def test_first_party_is_left_out_and_tag_from_reads_the_named_file(self):
        pins, lines = self.load(
            inventory(
                {"name": "ours", "origin": "first-party", "repository": "reg.example/ours", "tagPolicy": "release"},
                entry("gateway", f"v1.2.3@{DIGEST_A}"),
                {
                    "name": "base",
                    "origin": "build-time",
                    "repository": "reg.example/base",
                    "tagFrom": {"file": "tags.env", "key": "BASE_TAG"},
                },
            ),
            tags_env=f"# the base pin\nOTHER=1\nBASE_TAG=v9.9.9@{DIGEST_B}\n",
        )
        self.assertEqual([p["name"] for p in pins], ["gateway", "base"])
        self.assertEqual((pins[0]["tag"], pins[0]["digest"], pins[0]["source"]), ("v1.2.3", DIGEST_A, "images.json"))
        self.assertIn(f'"tag": "v1.2.3@{DIGEST_A}"', lines[pins[0]["line"] - 1])
        self.assertEqual(
            (pins[1]["tag"], pins[1]["digest"], pins[1]["source"], pins[1]["line"]),
            ("v9.9.9", DIGEST_B, "tags.env", 3),
        )

    def test_an_entry_with_no_pin_fails_the_run_as_a_fault_of_the_inventory(self):
        # A broken inventory is the state of the commit, and `make images-check`
        # fails a pull request for it. The report does not hide it as a row.
        broken = {"name": "no-pin", "origin": "third-party", "repository": "reg.example/no-pin"}
        with self.assertRaises(KeyError):
            self.load(inventory(entry("a", "v1.0.0"), broken))

    def test_a_tag_from_key_that_its_file_does_not_hold_gives_a_row_with_no_pin_and_no_age(self):
        base = {
            "name": "base",
            "origin": "build-time",
            "repository": "reg.example/base",
            "tagFrom": {"file": "tags.env", "key": "BASE_TAG"},
        }
        pins, _ = self.load(inventory(base), tags_env="OTHER=1\n")
        self.assertEqual((pins[0]["tag"], pins[0]["digest"], pins[0]["line"]), ("", "", None))
        row = report.assess(pins[0], None, FakeRegistry(), report.MAX_AGE_DAYS)
        self.assertEqual((row["pin"], row["age_days"], row["over_cadence"], row["not_checked"]), ("", None, False, []))

    def test_two_entries_with_the_same_pin_get_each_its_own_line(self):
        pins, lines = self.load(inventory(entry("a", "v1.0.0"), entry("b", "v1.0.0"), entry("ab", "v1.0.0")))
        numbers = [p["line"] for p in pins]
        self.assertEqual(len(set(numbers)), 3)
        for pin in pins:
            # The pin line of an entry comes after its own name line and before the next name line.
            name_line = next(n for n, text in enumerate(lines) if f'"name": "{pin["name"]}"' in text)
            self.assertIn('"tag": "v1.0.0"', lines[pin["line"] - 1])
            self.assertTrue(name_line < pin["line"] - 1 <= name_line + 3)


class PinAgeTest(GitRepoCase):
    def ages(self, now=NOW):
        return {p["name"]: report.pin_age_days(self.repo.root, p, now) for p in report.load_pins(self.repo.root)}

    def test_the_age_counts_from_the_commit_that_set_the_pin(self):
        self.repo.commit({"images.json": inventory(entry("a", "1.0.0"), entry("b", "2.0.0"))}, at=T0)
        self.repo.commit({"images.json": inventory(entry("a", "1.0.1"), entry("b", "2.0.0"))}, at=T0 + 60 * DAY)
        # A later commit that adds another entry does not make a pin younger.
        self.repo.commit(
            {"images.json": inventory(entry("a", "1.0.1"), entry("b", "2.0.0"), entry("c", "3.0.0"))}, at=T0 + 90 * DAY
        )
        self.assertEqual(self.ages(), {"a": 40, "b": 100, "c": 10})

    def test_a_pin_keeps_its_age_when_another_entry_with_the_same_pin_changes(self):
        # Five entries of one project hold the same tag. The age is the age of
        # the line of the entry, not of the text of the pin.
        self.repo.commit({"images.json": inventory(entry("a", "v1.0.0"), entry("b", "v1.0.0"))}, at=T0)
        self.repo.commit({"images.json": inventory(entry("a", "v1.0.0"), entry("b", "v1.0.1"))}, at=T0 + 90 * DAY)
        self.assertEqual(self.ages(), {"a": 100, "b": 10})
        self.repo.commit(
            {"images.json": inventory(entry("a", "v1.0.0"), entry("b", "v1.0.1"), entry("c", "v1.0.0"))},
            at=T0 + 95 * DAY,
        )
        self.assertEqual(self.ages(), {"a": 100, "b": 10, "c": 5})

    def test_a_pin_that_went_back_to_an_old_value_counts_from_the_way_back(self):
        self.repo.commit({"images.json": inventory(entry("a", "1.0.0"))}, at=T0)
        self.repo.commit({"images.json": inventory(entry("a", "1.0.1"))}, at=T0 + 10 * DAY)
        self.repo.commit({"images.json": inventory(entry("a", "1.0.0"))}, at=T0 + 20 * DAY)
        self.assertEqual(self.ages(), {"a": 80})

    def test_the_pin_of_tag_from_has_the_age_of_its_line_in_the_named_file(self):
        base = {"name": "base", "origin": "build-time", "repository": "r/base", "tagFrom": {"file": "tags.env", "key": "BASE_TAG"}}
        self.repo.commit({"images.json": inventory(base), "tags.env": "BASE_TAG=v1\n"}, at=T0)
        self.repo.commit({"images.json": inventory(base), "tags.env": "BASE_TAG=v2\n"}, at=T0 + 70 * DAY)
        self.assertEqual(self.ages(), {"base": 30})

    def test_git_that_cannot_answer_gives_no_age(self):
        pin = {"source": "images.json", "line": 4}
        failed = subprocess.CompletedProcess([], 128, stdout="", stderr="fatal: not a git repository")
        self.assertIsNone(report.pin_age_days(self.repo.root, pin, NOW, run=lambda *a, **k: failed))
        self.assertIsNone(report.pin_age_days(self.repo.root, {"source": "images.json", "line": None}, NOW))


class ReportTest(GitRepoCase):
    """The whole run on a small repository, with a registry in memory."""

    def setUp(self):
        super().setUp()
        old = [
            entry("old-behind", "1.0.0"),
            entry("old-current", "2.0.0"),
            entry("old-moved", f"3.0.0@{DIGEST_A}"),
            entry("unreachable", f"5.0.0@{DIGEST_A}"),
            entry("no-version", f"stable@{DIGEST_A}"),
        ]
        self.repo.commit({"images.json": inventory(*old)}, at=T0)
        self.repo.commit({"images.json": inventory(*old, entry("young-behind", "4.0.0"))}, at=T0 + 90 * DAY)
        self.registry = FakeRegistry(
            tags={
                "reg.example/old-behind": ["1.0.0", "1.0.4", "1.1.0"],
                "reg.example/old-current": ["2.0.0", "1.9.0"],
                "reg.example/old-moved": ["3.0.0"],
                "reg.example/unreachable": urllib.error.URLError("timed out"),
                "reg.example/young-behind": ["4.0.0", "4.0.1"],
            },
            digests={
                ("reg.example/old-moved", "3.0.0"): DIGEST_B,
                ("reg.example/unreachable", "5.0.0"): DIGEST_A,
                ("reg.example/no-version", "stable"): DIGEST_A,
            },
        )

    def run_report(self, *argv, env=None):
        out = io.StringIO()
        # The summary variable of a runner does not reach a test that does not set it.
        environ = {k: v for k, v in os.environ.items() if k != report.SUMMARY_ENV} | (env or {})
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out):
            code = report.main(["--root", str(self.repo.root), *argv], registry=self.registry, now=NOW)
        return code, out.getvalue()

    def rows(self, text):
        return {
            line.split("|")[1].strip(): [c.strip() for c in line.split("|")[2:-1]]
            for line in text.splitlines()
            if line.startswith("| `")
        }

    def test_each_pin_has_its_row_and_an_old_pin_does_not_fail_the_run(self):
        code, text = self.run_report()
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertEqual(
            rows["`old-behind`"],
            ["`1.0.0`", "**100** (more than 30)", "`1.0.4`", "`1.1.0`", "no digest pin", "—"],
        )
        self.assertEqual(rows["`old-current`"], ["`2.0.0`", "**100** (more than 30)", "—", "—", "no digest pin", "—"])
        self.assertEqual(rows["`old-moved`"], ["`3.0.0`", "**100** (more than 30)", "—", "—", "**new digest**", "—"])
        self.assertEqual(rows["`young-behind`"], ["`4.0.0`", "10", "`4.0.1`", "—", "no digest pin", "—"])

    def test_a_read_that_fails_shows_as_not_checked_and_keeps_the_other_read_of_the_pin(self):
        code, text = self.run_report()
        self.assertEqual(code, 0)
        row = self.rows(text)["`unreachable`"]
        # The tag list failed; the digest of the same pin was still read.
        self.assertEqual(row[:5], ["`5.0.0`", "**100** (more than 30)", "—", "—", "same"])
        # The text of a URLError has angle brackets; as markup the page would drop the reason.
        self.assertEqual(row[5], "tags: URLError: &lt;urlopen error timed out&gt;")

    def test_a_pin_with_no_version_in_its_tag_gets_the_digest_read_and_no_tag_list(self):
        _, text = self.run_report()
        self.assertEqual(self.rows(text)["`no-version`"], ["`stable`", "**100** (more than 30)", "—", "—", "same", "—"])
        self.assertNotIn(("tags", "reg.example/no-version"), self.registry.calls)

    def test_no_answer_of_a_registry_ends_the_run(self):
        # Faults that are no OSError, and bodies of another form than the API.
        faults = {
            "reg.example/old-behind": http.client.IncompleteRead(b"{"),
            "reg.example/old-current": http.client.BadStatusLine("x"),
            "reg.example/young-behind": AttributeError("'list' object has no attribute 'get'"),
        }
        self.registry._tags.update(faults)
        self.registry._tags["reg.example/old-moved"] = ["3.0.0", None, 7]
        self.registry._digests[("reg.example/no-version", "stable")] = ValueError("the answer has no header")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertTrue(rows["`old-behind`"][5].startswith("tags: IncompleteRead"))
        self.assertTrue(rows["`old-current`"][5].startswith("tags: BadStatusLine"))
        self.assertTrue(rows["`young-behind`"][5].startswith("tags: AttributeError"))
        self.assertTrue(rows["`old-moved`"][5].startswith("tags: TypeError"))
        # A digest that could not be read is not a new digest, and the pin is not due for it.
        self.assertEqual(rows["`no-version`"][4:], ["—", "digest: ValueError: the answer has no header"])
        self.assertIn("6 not checked", text)
        self.assertIn("upstream): `old-moved`.", text)

    def test_the_counts_and_the_due_line(self):
        _, text = self.run_report()
        self.assertIn(
            "6 third-party and build-time pins of `images.json`: 5 older than 30 days, "
            "2 with a newer version upstream, 1 with a tag that has a new digest, 1 not checked.",
            text,
        )
        # Due: old and something newer upstream. Not due: old and current, or behind and young.
        self.assertIn("upstream): `old-behind`, `old-moved`.", text)

    def test_a_pin_at_the_cadence_is_not_old_and_one_day_more_is(self):
        pin = {"name": "p", "repository": "reg.example/p", "tag": "stable", "digest": ""}
        cadence = report.MAX_AGE_DAYS
        self.assertFalse(report.assess(pin, cadence, FakeRegistry(), cadence)["over_cadence"])
        self.assertTrue(report.assess(pin, cadence + 1, FakeRegistry(), cadence)["over_cadence"])
        # The same border through the whole run: the old pins are 100 days old.
        _, text = self.run_report("--max-age-days", "100")
        self.assertIn("0 older than 100 days", text)
        _, text = self.run_report("--max-age-days", "99")
        self.assertIn("5 older than 99 days", text)

    def test_the_cadence_is_an_argument(self):
        _, text = self.run_report("--max-age-days", "5")
        self.assertIn("6 older than 5 days", text)
        self.assertIn("upstream): `old-behind`, `old-moved`, `young-behind`.", text)
        _, text = self.run_report("--max-age-days", "365")
        self.assertIn("0 older than 365 days", text)
        self.assertIn("upstream): none.", text)

    def test_the_report_goes_to_the_job_summary_and_changes_no_file_of_the_repository(self):
        before = (self.repo.root / "images.json").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            _, text = self.run_report(env={report.SUMMARY_ENV: str(summary)})
            self.assertEqual(summary.read_text(encoding="utf-8"), text)
        self.assertEqual((self.repo.root / "images.json").read_bytes(), before)
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=self.repo.root, check=True, capture_output=True, text=True
        )
        self.assertEqual(status.stdout, "")


class FakeResponse:
    def __init__(self, body=None, headers=None):
        self._body = json.dumps(body or {}).encode()
        self.headers = email.message.Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value

    def read(self, *_):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class RegistryClientTest(unittest.TestCase):
    """The client against an opener that records each request and answers from a list."""

    CHALLENGE = 'Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:o/i:pull"'
    NEXT = {"Link": '</v2/o/i/tags/list?n=1000&last=x>; rel="next"'}

    def opener(self, answers):
        self.requests = []

        def open_(request, timeout=None):
            self.requests.append((request.get_method(), request.full_url, dict(request.header_items())))
            answer = answers(len(self.requests)) if callable(answers) else answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        return open_

    @staticmethod
    def unauthorized(challenge):
        headers = email.message.Message()
        headers["WWW-Authenticate"] = challenge
        return urllib.error.HTTPError("u", 401, "Unauthorized", headers, None)

    def test_a_tag_list_follows_the_next_page_and_docker_hub_gets_its_api_host(self):
        first = FakeResponse({"tags": ["1.0.0"]}, {"Link": '</v2/library/nats/tags/list?n=1000&last=1.0.0>; rel="next"'})
        registry = report.Registry(self.opener([first, FakeResponse({"tags": ["1.0.1"]})]))
        self.assertEqual(registry.tags("docker.io/library/nats"), ["1.0.0", "1.0.1"])
        self.assertEqual(
            [url for _, url, _ in self.requests],
            [
                "https://registry-1.docker.io/v2/library/nats/tags/list?n=1000",
                "https://registry-1.docker.io/v2/library/nats/tags/list?n=1000&last=1.0.0",
            ],
        )

    def test_a_token_challenge_is_answered_with_one_anonymous_token_for_each_page(self):
        registry = report.Registry(
            self.opener(
                [
                    self.unauthorized(self.CHALLENGE),
                    FakeResponse({"token": "t0"}),
                    FakeResponse({"tags": ["a"]}, self.NEXT),
                    FakeResponse({"tags": ["b"]}, self.NEXT),
                    FakeResponse({"tags": None}),
                ]
            )
        )
        self.assertEqual(registry.tags("ghcr.io/o/i"), ["a", "b"])
        urls = [url for _, url, _ in self.requests]
        self.assertEqual(urls[1], "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fi%3Apull")
        self.assertEqual(urls[2], "https://ghcr.io/v2/o/i/tags/list?n=1000")
        # Three pages: one challenge, one token request, and the token on each page after it.
        self.assertEqual(len(self.requests), 5)
        self.assertEqual([h.get("Authorization") for _, _, h in self.requests[2:]], ["Bearer t0"] * 3)

    def test_a_token_that_became_too_old_is_asked_for_again(self):
        registry = report.Registry(
            self.opener(
                [
                    self.unauthorized(self.CHALLENGE),
                    FakeResponse({"token": "t0"}),
                    FakeResponse({"tags": ["a"]}, self.NEXT),
                    self.unauthorized(self.CHALLENGE),
                    FakeResponse({"access_token": "t1"}),
                    FakeResponse({"tags": ["b"]}),
                ]
            )
        )
        self.assertEqual(registry.tags("ghcr.io/o/i"), ["a", "b"])
        self.assertEqual(self.requests[-1][2].get("Authorization"), "Bearer t1")

    def test_another_http_fault_is_not_retried(self):
        fault = urllib.error.HTTPError("u", 404, "Not Found", email.message.Message(), None)
        registry = report.Registry(self.opener([fault]))
        with self.assertRaises(urllib.error.HTTPError):
            registry.tags("quay.io/o/i")
        self.assertEqual(len(self.requests), 1)

    def test_a_tag_list_that_names_a_next_page_with_no_end_stops(self):
        # The fault is a count of requests, not a time: the loop ends by itself.
        registry = report.Registry(self.opener(lambda _: FakeResponse({"tags": ["a"]}, self.NEXT)))
        with self.assertRaisesRegex(ValueError, "more than 200 pages"):
            registry.tags("quay.io/o/i")
        self.assertEqual(len(self.requests), report.MAX_TAG_PAGES)

    def test_the_digest_is_a_head_request_and_reads_no_image(self):
        registry = report.Registry(self.opener([FakeResponse(headers={"Docker-Content-Digest": DIGEST_A})]))
        self.assertEqual(registry.digest("quay.io/o/i", "v1"), DIGEST_A)
        method, url, headers = self.requests[0]
        self.assertEqual((method, url), ("HEAD", "https://quay.io/v2/o/i/manifests/v1"))
        self.assertIn("application/vnd.oci.image.index.v1+json", headers["Accept"])

    def test_an_answer_with_no_digest_header_is_a_fault_and_not_a_new_digest(self):
        registry = report.Registry(self.opener([FakeResponse()]))
        with self.assertRaisesRegex(ValueError, "no Docker-Content-Digest header"):
            registry.digest("quay.io/o/i", "v1")


class WorkflowAndDocsTest(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))

    def test_the_workflow_starts_on_a_schedule_and_by_hand_only(self):
        # PyYAML reads the key `on` as the boolean True.
        triggers = self.workflow.get("on") or self.workflow[True]
        self.assertEqual(set(triggers), {"schedule", "workflow_dispatch"})

    def test_the_workflow_can_only_read(self):
        # The report changes no pin and opens no pull request: no job has a
        # permission that writes, and the file names no secret.
        self.assertEqual(self.workflow["permissions"], {})
        for job in self.workflow["jobs"].values():
            self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertNotIn("secrets.", WORKFLOW_FILE.read_text(encoding="utf-8"))

    def test_the_checkout_has_the_history_that_the_age_needs(self):
        steps = [s for job in self.workflow["jobs"].values() for s in job["steps"]]
        checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertTrue(any("scripts/image_pin_report.py" in s.get("run", "") for s in steps))

    def test_the_docs_state_the_cadence_of_the_script(self):
        text = " ".join(CADENCE_DOC.read_text(encoding="utf-8").split())
        self.assertIn(f"The cadence is {report.MAX_AGE_DAYS} days as a first value", text)


if __name__ == "__main__":
    unittest.main()
