#!/usr/bin/env python3
"""Unit tests for the image pin report.

Run: cd scripts && python3 -m unittest test_image_pin_report

Nothing reaches the network and nothing starts `crane`: the report gets a
registry that answers from a dict, and the `crane` wrapper gets a command
runner that answers from a list. The age of a pin is read with git from a small
repository that each test builds. The workflow file is read as YAML, because a
wrong trigger, permission or tool pin shows only on a runner.
"""

import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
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
DIGEST_C = "sha256:" + "c" * 64
# The override of the NATS hop entries of images.json.
HOP_OVERRIDE = "A2A_NATS_HOP_IMAGES"
# The identity and the signing switch go on the command line, so that the test
# commits need no git configuration of the host and change none.
GIT_IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false")
# The tools of the host that the run text of the install step needs.
STEP_TOOLS = ("bash", "tar", "sha256sum")
# Stands in for curl: it writes the archive of the test to the file after `-o`.
CURL_STAND_IN = """#!/bin/sh
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then cp "{archive}" "$2"; exit 0; fi
  shift
done
exit 2
"""
# Stands in for sudo: it records its command and does the `install` into a folder of the test.
SUDO_STAND_IN = """#!/bin/sh
echo "$@" > "{calls}"
[ "$1" = "install" ] || exit 2
cp "$4" "{bin}/crane"
chmod 0755 "{bin}/crane"
"""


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

    def __init__(self, tags=None, digests=None, platforms=None, mirror=None):
        self._tags, self._digests, self.calls = tags or {}, digests or {}, []
        # The references that the mirror serves: a list, or a dict that gives a fault for a reference.
        # The mirror has no manifest for a reference that is not here.
        self._mirror = mirror if isinstance(mirror, dict) else dict.fromkeys(mirror or [])
        # The entry digests of each reference (`:tag`, `@digest`). One that is not here is no index.
        self._platforms = platforms or {}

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

    def entry_digests(self, repository, reference):
        self.calls.append(("entry_digests", repository, reference))
        return self._answer({(repository, reference): [], **self._platforms}, (repository, reference))

    def read_manifest(self, reference):
        self.calls.append(("read_manifest", reference))
        fault = self._mirror.get(reference, RuntimeError("MANIFEST_UNKNOWN: manifest unknown"))
        if fault is not None:
            raise fault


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
                "reg.example/unreachable": RuntimeError(
                    "`crane ls reg.example/unreachable` failed with exit code 1: "
                    "unexpected status code 503: <html>busy</html>"
                ),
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
        # The error text of a registry can have angle brackets; as markup the page would drop it.
        self.assertEqual(
            row[5],
            "tags: RuntimeError: `crane ls reg.example/unreachable` failed with exit code 1: "
            "unexpected status code 503: &lt;html&gt;busy&lt;/html&gt;",
        )

    def test_a_pin_with_no_version_in_its_tag_gets_the_digest_read_and_no_tag_list(self):
        _, text = self.run_report()
        self.assertEqual(self.rows(text)["`no-version`"], ["`stable`", "**100** (more than 30)", "—", "—", "same", "—"])
        self.assertNotIn(("tags", "reg.example/no-version"), self.registry.calls)

    def test_no_read_that_fails_ends_the_run(self):
        # A time limit, a missing command, a failed command and a network fault.
        faults = {
            "reg.example/old-behind": subprocess.TimeoutExpired(["crane", "ls", "reg.example/old-behind"], 300),
            "reg.example/old-current": FileNotFoundError(2, "No such file or directory", "crane"),
            "reg.example/young-behind": RuntimeError("`crane ls reg.example/young-behind` failed with exit code 1: denied"),
            "reg.example/old-moved": OSError("Network is unreachable"),
        }
        self.registry._tags.update(faults)
        self.registry._digests[("reg.example/no-version", "stable")] = ValueError("`crane digest` gave no digest")
        code, text = self.run_report()
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertTrue(rows["`old-behind`"][5].startswith("tags: TimeoutExpired"))
        self.assertTrue(rows["`old-current`"][5].startswith("tags: FileNotFoundError"))
        self.assertTrue(rows["`young-behind`"][5].startswith("tags: RuntimeError"))
        self.assertTrue(rows["`old-moved`"][5].startswith("tags: OSError"))
        # A digest that could not be read is not a new digest, and the pin is not due for it.
        self.assertEqual(rows["`no-version`"][4:], ["—", "digest: ValueError: `crane digest` gave no digest"])
        self.assertIn("6 not checked", text)
        self.assertIn("upstream): `old-moved`.", text)

    def test_a_run_with_no_crane_shows_each_read_as_not_checked_and_does_not_fail(self):
        def no_crane(argv, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", argv[0])

        self.registry = report.Crane(run=no_crane)
        code, text = self.run_report()
        self.assertEqual(code, 0)
        rows = self.rows(text)
        self.assertEqual(len(rows), 6)
        for name, row in rows.items():
            self.assertIn("FileNotFoundError", row[5], name)
            self.assertIn("crane", row[5], name)
        self.assertIn("6 not checked", text)
        self.assertIn("upstream): none.", text)

    def test_the_counts_and_the_due_line(self):
        _, text = self.run_report()
        self.assertIn(
            "6 third-party and build-time pins of `images.json`: 5 older than 30 days, "
            "2 with a newer version upstream, 1 with a tag that has a new digest, 1 not checked.",
            text,
        )
        # Due: old and something newer upstream. Not due: old and current, or behind and young.
        self.assertIn("upstream): `old-behind`, `old-moved`.", text)

    def test_a_newer_line_does_not_make_a_pin_with_a_hold_due_and_a_newer_patch_still_does(self):
        def due_names(*entries):
            if entries:
                self.repo.commit({"images.json": inventory(*entries)}, at=T0)
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "output.txt"
                code, text = self.run_report("--tracking-output", str(output))
                data = json.loads(output.read_text(encoding="utf-8").partition("=")[2])
            self.assertEqual(code, 0)
            return [pin["name"] for pin in data["pins"]], self.rows(text)

        self.registry = FakeRegistry(tags={"reg.example/kept": ["1.0.0", "1.1.0", "2.0.0"]}, digests={})
        hold = {"lineHeld": "The owners keep this line."}
        # With no hold, the newer line makes the old pin due.
        names, rows = due_names(entry("kept", "1.0.0"))
        self.assertEqual((names, rows["`kept`"][3]), (["kept"], "`2.0.0`"))
        # With the hold, the same pin is not due, so it is not in the data of the tracking issue.
        names, rows = due_names(dict(entry("kept", "1.0.0"), **hold))
        self.assertEqual((names, rows["`kept`"][3]), ([], report.NO_VALUE))
        # The same inventory, and the registry has a newer patch of the held line: the pin is due for it.
        self.registry = FakeRegistry(tags={"reg.example/kept": ["1.0.0", "1.0.3", "2.0.0"]}, digests={})
        names, rows = due_names()
        self.assertEqual((names, rows["`kept`"][2:4]), (["kept"], ["`1.0.3`", report.NO_VALUE]))

    def test_the_tracking_output_holds_the_due_pins_and_the_old_pins_with_a_failed_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            output.write_text("earlier=1\n", encoding="utf-8")
            code, _ = self.run_report("--tracking-output", str(output))
            lines = output.read_text(encoding="utf-8").splitlines()
        # One more line `name=value` behind what the file had.
        self.assertEqual((code, lines[0], len(lines)), (0, "earlier=1", 2))
        name, _, value = lines[1].partition("=")
        self.assertEqual(name, report.TRACKING_OUTPUT)
        data = json.loads(value)
        self.assertEqual(sorted(data), ["made_at", "max_age_days", "pins", "pins_sha256"])
        self.assertEqual(data["made_at"], NOW.strftime(report.TRACKING_TIME_FORMAT))
        self.assertEqual(data["max_age_days"], report.MAX_AGE_DAYS)
        self.assertEqual(data["pins_sha256"], report.pins_sha256(report.load_pins(self.repo.root)))

        def pin(name, tag, **fields):
            base = {"newer_patch": None, "newer_line": None, "digest_moved": None, "not_checked": False}
            return {"name": name, "pin": tag, "age_days": 100, **base, **fields}

        # The same two pins as the due line, and the old pin whose tag list failed. Not in it:
        # old and current, old with no version and the same digest, behind and young.
        self.assertEqual(
            data["pins"],
            [
                pin("old-behind", "1.0.0", newer_patch="1.0.4", newer_line="1.1.0"),
                pin("old-moved", "3.0.0", digest_moved=True),
                pin("unreachable", "5.0.0", digest_moved=False, not_checked=True),
            ],
        )
        # The error text of the failed read is in the summary only.
        self.assertNotIn("busy", value)

    def test_the_sum_over_the_pins_changes_with_a_name_a_tag_or_a_digest(self):
        pins = [{"name": "a", "repository": "reg.example/a", "tag": "1.0.0", "digest": ""}]
        base = report.pins_sha256(pins)
        self.assertRegex(base, r"^[0-9a-f]{64}$")
        self.assertEqual(base, report.pins_sha256([dict(pins[0], source="images.json", line=3)]))
        for change in ({"name": "b"}, {"repository": "reg.example/b"}, {"tag": "1.0.1"}, {"digest": DIGEST_A}):
            self.assertNotEqual(base, report.pins_sha256([dict(pins[0], **change)]), change)
        self.assertNotEqual(base, report.pins_sha256(pins * 2))

    def test_a_nats_hop_holds_its_line_and_still_gets_patch_and_digest_reads(self):
        """A hop pins the version a bus upgrade steps through: a newer line upstream
        is never work for it, so it alone must not make the pin due."""
        repo = "docker.io/library/nats"
        tags = {repo: ["2.12.15-alpine", "2.12.16-alpine", "2.14.10-alpine"]}
        digests = {(repo, "2.12.15-alpine"): DIGEST_A}
        held = {"name": "nats-hop-2-12-15", "repository": repo, "tag": "2.12.15-alpine", "digest": DIGEST_A, "line_held": True}
        row = report.assess(held, 100, FakeRegistry(tags, digests), report.MAX_AGE_DAYS)
        self.assertIsNone(row["newer_line"])
        self.assertEqual(row["newer_patch"], "2.12.16-alpine")
        self.assertFalse(row["digest_moved"])
        self.assertTrue(report.is_due(row))
        tags[repo].remove("2.12.16-alpine")
        row = report.assess(held, 100, FakeRegistry(tags, digests), report.MAX_AGE_DAYS)
        self.assertFalse(report.is_due(row))
        # A new digest of the tag alone makes the held pin due.
        moved = {(repo, "2.12.15-alpine"): DIGEST_B}
        row = report.assess(held, 100, FakeRegistry(tags, moved), report.MAX_AGE_DAYS)
        self.assertEqual((row["newer_line"], row["digest_moved"], report.is_due(row)), (None, True, True))
        # The same pin without the mark is due for the newer line.
        row = report.assess(dict(held, line_held=False), 100, FakeRegistry(tags, digests), report.MAX_AGE_DAYS)
        self.assertEqual(row["newer_line"], "2.14.10-alpine")
        self.assertTrue(report.is_due(row))

    def test_an_entry_states_its_hold_and_no_other_entry_holds_its_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hop = dict(entry("nats-hop-2-12-15", "2.12.15-alpine"), override=HOP_OVERRIDE, lineHeld="A bus upgrade steps through it.")
            kept = dict(entry("gateway", "v1.108.6"), lineHeld="The owners keep this line.")
            pin = dict(entry("nats", "2.10.29-alpine"), override="A2A_NATS_IMAGE")
            # The override of a hop states no hold by itself: the entry states it.
            bare = dict(entry("nats-hop-2-11-17", "2.11.17-alpine"), override=HOP_OVERRIDE)
            # A `build-time` entry and an entry that reads its tag from a file state a hold the same way.
            base = dict(entry("python", "3.13-slim", origin="build-time"), lineHeld="The owners keep this line.")
            from_file = {"name": "hermes", "origin": "build-time", "repository": "reg.example/hermes", "tagFrom": {"file": "tags.env", "key": "TAG"}, "lineHeld": "The owners keep this line."}
            (root / "tags.env").write_text("TAG=v1.2.3\n", encoding="utf-8")
            (root / "images.json").write_text(inventory(pin, hop, kept, bare, base, from_file), encoding="utf-8")
            held = {p["name"]: p["line_held"] for p in report.load_pins(root)}
        self.assertEqual(held, {"nats": False, "nats-hop-2-12-15": True, "gateway": True, "nats-hop-2-11-17": False, "python": True, "hermes": True})

    def test_a_hold_with_no_reason_fails_the_run_as_a_fault_of_the_inventory(self):
        for value in ("", "  ", True, None, 1, ["a reason"]):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                broken = dict(entry("gateway", "v1.108.6"), lineHeld=value)
                (root / "images.json").write_text(inventory(entry("a", "v1.0.0"), broken), encoding="utf-8")
                with self.assertRaises(ValueError, msg=repr(value)):
                    report.load_pins(root)

    def test_each_nats_hop_of_the_inventory_states_its_hold(self):
        """Each hop entry of images.json states its hold: a hop entry with no hold, when it is
        older than the cadence, is due for a newer line."""
        hops = [i["name"] for i in json.loads((REPO_ROOT / "images.json").read_text(encoding="utf-8"))["images"] if i.get("override") == HOP_OVERRIDE]
        held = {p["name"]: p["line_held"] for p in report.load_pins(REPO_ROOT)}
        self.assertTrue(hops)
        self.assertEqual({name: held.get(name) for name in hops}, {name: True for name in hops})

    def test_each_pin_holds_the_origin_of_its_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entries = [entry("proxy", "1.0.0"), entry("base", "2.0.0", origin="build-time")]
            (root / "images.json").write_text(inventory(*entries), encoding="utf-8")
            origins = {p["name"]: p["origin"] for p in report.load_pins(root)}
        self.assertEqual(origins, {"proxy": "third-party", "base": "build-time"})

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

    def digest_row(self, origin, age, served, pinned=DIGEST_A):
        """The row of a pin by digest of `origin`, whose tag serves `served` (an exception: the read fails)."""
        pin = {"name": "p", "origin": origin, "repository": "reg.example/p", "tag": "stable", "digest": pinned}
        registry = FakeRegistry(digests={("reg.example/p", "stable"): served})
        return report.assess(pin, age, registry, report.MAX_AGE_DAYS)

    def test_a_new_digest_makes_a_build_time_pin_due_at_any_age_and_a_third_party_pin_only_past_the_cadence(self):
        inside, past = report.MAX_AGE_DAYS, report.MAX_AGE_DAYS + 1
        self.assertEqual(report.DUE_AT_ONCE_ORIGINS, ("build-time",))
        for origin, age, due in (
            ("build-time", 0, True),
            ("build-time", inside, True),
            ("build-time", past, True),
            # git gave no age: the new digest alone is enough.
            ("build-time", None, True),
            ("third-party", 0, False),
            ("third-party", inside, False),
            ("third-party", past, True),
        ):
            row = self.digest_row(origin, age, DIGEST_B)
            self.assertTrue(row["digest_moved"], (origin, age))
            self.assertEqual(report.is_due(row), due, (origin, age))
            # A third-party pin with no age and a new digest is still one that the report cannot say.
            self.assertEqual(report.cannot_say(row), origin == "third-party" and age is None, (origin, age))

    def platform_row(self, origin, platforms, tag="stable", pinned=()):
        """The row of a pin DIGEST_A whose tag serves DIGEST_B. `platforms` is the answer of the read of
        the tag, and `pinned` of the read of the pin itself (empty: the pin is the manifest of one image)."""
        pin = {"name": "p", "origin": origin, "repository": "reg.example/p", "tag": tag, "digest": DIGEST_A}
        registry = FakeRegistry(
            tags={"reg.example/p": [tag]},
            digests={("reg.example/p", tag): DIGEST_B},
            platforms={("reg.example/p", f":{tag}"): platforms, ("reg.example/p", f"@{DIGEST_A}"): pinned},
        )
        return report.assess(pin, 0, registry, report.MAX_AGE_DAYS), registry

    def test_a_pin_that_is_an_index_is_a_new_digest_also_when_the_tag_names_it_as_an_entry(self):
        # An upstream that pushes a release tag again can name the old index as an entry of the new one.
        # The pin itself says what it is: an index is no platform, so the move and its line stay.
        for pinned in ([DIGEST_C], RuntimeError("the registry does not have the pin")):
            row, registry = self.platform_row("build-time", [DIGEST_A], tag="1.2.3", pinned=pinned)
            self.assertIs(row["digest_moved"], True, repr(pinned))
            self.assertEqual(row["not_checked"], [], repr(pinned))
            self.assertTrue(report.is_due(row) and row["release_tag"], repr(pinned))
            self.assertEqual(
                registry.calls[-2:],
                [("entry_digests", "reg.example/p", ":1.2.3"), ("entry_digests", "reg.example/p", f"@{DIGEST_A}")],
            )

    def test_a_pin_that_is_one_platform_of_its_tag_is_not_checked_and_not_due(self):
        for origin in report.REPORTED_ORIGINS:
            row, _ = self.platform_row(origin, [DIGEST_C, DIGEST_A])
            self.assertIsNone(row["digest_moved"], origin)
            self.assertEqual(row["not_checked"], [report.PLATFORM_PIN_FAULT], origin)
            self.assertFalse(report.is_due(row), origin)
            # A build-time pin by digest that the report cannot compare stays in the tracking data.
            self.assertEqual(report.cannot_say(row), origin == "build-time", origin)

    def test_a_tag_with_other_platforms_or_a_platform_read_that_fails_keeps_the_new_digest(self):
        for platforms in ([DIGEST_C], [], RuntimeError("busy"), ValueError("no JSON"), KeyError("digest")):
            row, _ = self.platform_row("build-time", platforms)
            self.assertIs(row["digest_moved"], True, repr(platforms))
            self.assertEqual(row["not_checked"], [], repr(platforms))
            self.assertTrue(report.is_due(row), repr(platforms))

    def test_the_platforms_are_read_only_for_a_tag_with_a_new_digest(self):
        _, registry = self.platform_row("build-time", [DIGEST_C])
        # The tag does not hold the pin, so the pin itself is not read.
        self.assertEqual([call[0] for call in registry.calls], ["digest", "entry_digests"])
        for served in (DIGEST_A, RuntimeError("busy")):
            registry = FakeRegistry(digests={("reg.example/p", "stable"): served})
            pin = {"name": "p", "origin": "build-time", "repository": "reg.example/p", "tag": "stable", "digest": DIGEST_A}
            report.assess(pin, 0, registry, report.MAX_AGE_DAYS)
            self.assertEqual([call[0] for call in registry.calls], ["digest"], repr(served))

    def test_a_release_tag_is_a_version_with_a_patch_number_and_no_suffix(self):
        for tag, release in (
            ("v2026.9.14", True),
            ("v1.39.6", True),
            ("5.2.1", True),
            ("1.2.3.4", True),
            ("1.27.5-alpine", False),
            ("0.8.7-pg15", False),
            ("3.14-slim", False),
            ("3.14", False),
            ("26", False),
            ("nonroot", False),
            ("trixie-slim", False),
            ("", False),
            (None, False),
        ):
            self.assertEqual(report.is_release_tag(tag), release, repr(tag))

    def test_the_report_names_a_release_tag_with_a_new_digest_and_no_other_tag(self):
        text = (self.repo.root / "images.json").read_text(encoding="utf-8")
        more = [
            entry("rebuilt-moved", f"1.27.5-alpine@{DIGEST_A}", origin="build-time"),
            entry("release-same", f"9.0.0@{DIGEST_A}", origin="build-time"),
            entry("release-platform", f"9.1.0@{DIGEST_A}", origin="build-time"),
            entry("young-release", f"9.2.0@{DIGEST_A}"),
        ]
        self.repo.commit({"images.json": inventory(*json.loads(text)["images"], *more)}, at=T0 + 95 * DAY)
        for name, served in (("rebuilt-moved", DIGEST_B), ("release-same", DIGEST_A), ("release-platform", DIGEST_B)):
            tag = next(e["tag"] for e in more if e["name"] == name).partition("@")[0]
            self.registry._tags[f"reg.example/{name}"] = [tag]
            self.registry._digests[(f"reg.example/{name}", tag)] = served
        self.registry._platforms[("reg.example/release-platform", ":9.1.0")] = [DIGEST_A]
        # A release tag of a third-party pin inside the cadence: not due, and still in the line.
        self.registry._tags["reg.example/young-release"] = ["9.2.0"]
        self.registry._digests[("reg.example/young-release", "9.2.0")] = DIGEST_B
        _, text = self.run_report()
        # `old-moved` (3.0.0) and `young-release` are the release tags with a new digest.
        self.assertIn("\n\n" + report.RELEASE_TAG_MOVED.format(names="`old-moved`, `young-release`") + "\n\n", text)
        self.assertNotIn("`young-release`", text.split("Due for a refresh")[1].split("\n")[0])
        self.assertEqual(text.count("A release tag has a new digest"), 1)
        rows = self.rows(text)
        self.assertEqual(rows["`rebuilt-moved`"][-2:], ["**new digest**", "—"])
        self.assertEqual(rows["`release-platform`"][-2:], ["—", report.PLATFORM_PIN_FAULT])

    def test_a_run_with_no_release_tag_that_moved_has_no_such_line(self):
        self.registry._digests[("reg.example/old-moved", "3.0.0")] = DIGEST_A
        _, text = self.run_report()
        self.assertNotIn("A release tag has a new digest", text)

    def test_a_digest_that_did_not_change_makes_no_pin_due(self):
        for origin in report.REPORTED_ORIGINS:
            for age in (0, report.MAX_AGE_DAYS, report.MAX_AGE_DAYS + 1, None):
                row = self.digest_row(origin, age, DIGEST_A)
                self.assertIs(row["digest_moved"], False, (origin, age))
                self.assertFalse(report.is_due(row), (origin, age))
                self.assertFalse(report.cannot_say(row), (origin, age))

    def test_a_newer_version_alone_makes_a_build_time_pin_due_only_past_the_cadence(self):
        pin = {"name": "p", "origin": "build-time", "repository": "reg.example/p", "tag": "1.0.0", "digest": DIGEST_A}
        registry = FakeRegistry(tags={"reg.example/p": ["1.0.0", "1.0.1"]}, digests={("reg.example/p", "1.0.0"): DIGEST_A})
        self.assertFalse(report.is_due(report.assess(pin, report.MAX_AGE_DAYS, registry, report.MAX_AGE_DAYS)))
        self.assertTrue(report.is_due(report.assess(pin, report.MAX_AGE_DAYS + 1, registry, report.MAX_AGE_DAYS)))

    def test_a_failed_digest_read_inside_the_cadence_is_cannot_say_for_a_build_time_pin_only(self):
        fault = RuntimeError("busy")
        for origin, cannot_say in (("build-time", True), ("third-party", False)):
            row = self.digest_row(origin, 0, fault)
            self.assertIsNone(row["digest_moved"], origin)
            self.assertFalse(report.is_due(row), origin)
            self.assertEqual(report.cannot_say(row), cannot_say, origin)
        # A build-time pin by tag alone has no digest to read.
        row = self.digest_row("build-time", 0, fault, pinned="")
        self.assertFalse(report.cannot_say(row))

    def test_the_whole_run_names_a_young_build_time_pin_with_a_new_digest_and_no_young_third_party_one(self):
        text = (self.repo.root / "images.json").read_text(encoding="utf-8")
        young = [
            entry("young-base-moved", f"6.0.0@{DIGEST_A}", origin="build-time"),
            entry("young-base-same", f"7.0.0@{DIGEST_A}", origin="build-time"),
            entry("young-moved", f"8.0.0@{DIGEST_A}"),
        ]
        entries = json.loads(text)["images"] + young
        self.repo.commit({"images.json": inventory(*entries)}, at=T0 + 95 * DAY)
        for name, served in (("young-base-moved", DIGEST_B), ("young-base-same", DIGEST_A), ("young-moved", DIGEST_B)):
            tag = next(e["tag"] for e in young if e["name"] == name).partition("@")[0]
            self.registry._tags[f"reg.example/{name}"] = [tag]
            self.registry._digests[(f"reg.example/{name}", tag)] = served
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            _, text = self.run_report("--tracking-output", str(output))
            data = json.loads(output.read_text(encoding="utf-8").partition("=")[2])
        rows = self.rows(text)
        self.assertEqual(rows["`young-base-moved`"], ["`6.0.0`", "5", "—", "—", "**new digest**", "—"])
        self.assertEqual(rows["`young-moved`"], ["`8.0.0`", "5", "—", "—", "**new digest**", "—"])
        self.assertIn(
            "Due for a refresh (a `build-time` pin whose tag has a new digest, at any age; a pin older than "
            "30 days, with a newer version or digest upstream): `old-behind`, `old-moved`, `young-base-moved`.",
            text,
        )
        listed = {pin["name"]: (pin["age_days"], pin["digest_moved"], pin["not_checked"]) for pin in data["pins"]}
        self.assertEqual(listed["young-base-moved"], (5, True, False))
        self.assertEqual(sorted(listed), ["old-behind", "old-moved", "unreachable", "young-base-moved"])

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


class MovesTest(GitRepoCase):
    """The pins that can move (`--moves-output`), on a small repository with a registry in memory."""

    GOLANG = "docker.io/library/golang"
    PYTHON = "docker.io/library/python"
    DISTROLESS = "gcr.io/distroless/static"

    def base(self, name, tag, repository, **fields):
        return entry(name, tag, origin="build-time", repository=repository) | fields

    def setUp(self):
        super().setUp()
        entries = [
            # Three moves: one that the mirror serves, one that it does not, one that is not on Docker Hub.
            self.base("golang", f"1.27.5-alpine@{DIGEST_A}", self.GOLANG),
            self.base("python", f"3.14-slim@{DIGEST_A}", self.PYTHON),
            self.base("distroless-static", f"nonroot@{DIGEST_A}", self.DISTROLESS),
            # No move: the tag has the digest of the pin.
            self.base("debian", f"trixie-slim@{DIGEST_A}", "docker.io/library/debian"),
            # No move, and not in `not_checked`: a release tag, a hold, a pin in another file and a
            # third-party pin, each with a new digest of its tag, and a pin with no digest.
            self.base("envoy", f"v1.39.6@{DIGEST_A}", "docker.io/envoyproxy/envoy"),
            self.base("held", f"2-slim@{DIGEST_A}", "docker.io/library/held", lineHeld="The owners keep it."),
            {
                "name": "hermes-agent",
                "origin": "build-time",
                "repository": "docker.io/nousresearch/hermes-agent",
                "tagFrom": {"file": "tags.env", "key": "HERMES_AGENT_TAG"},
            },
            self.base("no-digest", "9-slim", "docker.io/library/no-digest"),
            entry("third-party", f"stable@{DIGEST_A}", repository="docker.io/library/third-party"),
            # Not checked: the digest read fails, and a pin that is the digest of one platform.
            self.base("unreachable", f"1-slim@{DIGEST_A}", "docker.io/library/unreachable"),
            self.base("platform", f"3-slim@{DIGEST_A}", "docker.io/library/platform"),
        ]
        self.repo.commit(
            {"images.json": inventory(*entries), "tags.env": f"HERMES_AGENT_TAG=v1@{DIGEST_A}\n"}, at=T0 + 99 * DAY
        )
        moved = ("golang", "1.27.5-alpine"), ("python", "3.14-slim"), ("held", "2-slim"), ("third-party", "stable")
        self.served = f"mirror.gcr.io/library/golang@{DIGEST_B}"
        self.registry = FakeRegistry(
            digests={
                **{(f"docker.io/library/{name}", tag): DIGEST_B for name, tag in moved},
                (self.DISTROLESS, "nonroot"): DIGEST_C,
                ("docker.io/library/debian", "trixie-slim"): DIGEST_A,
                ("docker.io/envoyproxy/envoy", "v1.39.6"): DIGEST_B,
                ("docker.io/nousresearch/hermes-agent", "v1"): DIGEST_B,
                ("docker.io/library/unreachable", "1-slim"): RuntimeError("unexpected status code 503: busy"),
                ("docker.io/library/platform", "3-slim"): DIGEST_B,
            },
            platforms={("docker.io/library/platform", ":3-slim"): [DIGEST_A, DIGEST_C]},
            mirror=[self.served],
        )

    def run_report(self, *argv, env=None):
        out = io.StringIO()
        environ = {k: v for k, v in os.environ.items() if k != report.SUMMARY_ENV} | (env or {})
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out):
            code = report.main(["--root", str(self.repo.root), *argv], registry=self.registry, now=NOW)
        return code, out.getvalue()

    def moves(self, *argv):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            output.write_text("earlier=1\n", encoding="utf-8")
            code, text = self.run_report("--moves-output", str(output), *argv)
            lines = output.read_text(encoding="utf-8").splitlines()
        self.assertEqual(code, 0)
        return lines, text

    def mirror_reads(self):
        return [call[1] for call in self.registry.calls if call[0] == "read_manifest"]

    def test_the_moves_output_holds_each_move_with_its_new_pin_and_the_word_of_the_mirror(self):
        lines, _ = self.moves()
        # One more line `name=value` behind what the file had.
        self.assertEqual((lines[0], len(lines)), ("earlier=1", 2))
        name, _, value = lines[1].partition("=")
        # The name of the step output is a part of the contract with the reader of the line.
        self.assertEqual((name, report.MOVES_OUTPUT), ("moves", "moves"))
        data = json.loads(value)
        # The keys are the contract with the reader of the line, in this order.
        self.assertEqual(list(data), ["made_at", "pins_sha256", "not_checked", "moves"])
        self.assertEqual(list(data), list(report.MOVES_DATA_KEYS))
        self.assertEqual(
            [list(record) for record in data["moves"]], [["name", "repository", "tag", "old", "new", "mirror"]] * 3
        )
        self.assertEqual(data["made_at"], NOW.strftime(report.TRACKING_TIME_FORMAT))
        self.assertEqual(data["pins_sha256"], report.pins_sha256(report.load_pins(self.repo.root)))

        def move(name, repository, tag, new, mirror):
            return {
                "name": name,
                "repository": repository,
                "tag": tag,
                "old": f"{tag}@{DIGEST_A}",
                "new": f"{tag}@{new}",
                "mirror": mirror,
            }

        # In the order of the inventory. Not in it: the same digest, the release tag, the hold, the pin
        # of another file, the pin with no digest and the third-party pin.
        self.assertEqual(
            data["moves"],
            [
                move("golang", self.GOLANG, "1.27.5-alpine", DIGEST_B, "served"),
                move("python", self.PYTHON, "3.14-slim", DIGEST_B, "not-served"),
                move("distroless-static", self.DISTROLESS, "nonroot", DIGEST_C, "none"),
            ],
        )
        # The failed read and the platform digest: the report cannot say if the pin moved.
        self.assertEqual(data["not_checked"], ["unreachable", "platform"])
        # The error text of a failed read is not in the data.
        self.assertNotIn("busy", value)
        self.assertNotIn("503", value)

    def test_the_mirror_is_read_one_time_for_each_move_of_docker_hub_and_for_no_other_pin(self):
        self.moves()
        # The new digest of the tag, on the mirror, with the path behind `docker.io/`. No read for the
        # repository of another registry, for a pin that did not move, and for a pin that is no move.
        self.assertEqual(
            self.mirror_reads(),
            [self.served, f"mirror.gcr.io/library/python@{DIGEST_B}"],
        )

    def test_a_run_with_no_moves_option_reads_no_mirror_and_has_no_part_on_moves(self):
        code, text = self.run_report()
        self.assertEqual(code, 0)
        self.assertEqual(self.mirror_reads(), [])
        self.assertNotIn("Pins to move", text)
        # The option adds its part behind the report and changes no line of it.
        _, with_option = self.moves()
        self.assertTrue(with_option.startswith(text))
        self.assertIn("### Pins to move", with_option[len(text) :])

    def test_the_report_names_each_move_with_its_new_pin_the_mirror_and_the_pins_not_checked(self):
        _, text = self.moves()
        part = text[text.index("### Pins to move") :]
        rows = {
            line.split("|")[1].strip(): [c.strip() for c in line.split("|")[2:-1]]
            for line in part.splitlines()
            if line.startswith("| `")
        }
        self.assertEqual(
            rows,
            {
                "`golang`": [f"`1.27.5-alpine@{DIGEST_B}`", report.MIRROR_TEXT["served"]],
                "`python`": [f"`3.14-slim@{DIGEST_B}`", report.MIRROR_TEXT["not-served"]],
                "`distroless-static`": [f"`nonroot@{DIGEST_C}`", report.MIRROR_TEXT["none"]],
            },
        )
        self.assertIn("Not checked (the report did not compare the digest): `unreachable`, `platform`.", part)
        # The first lines name each kind of pin that is not in this part.
        self.assertIn(
            "A release tag, an entry with a hold and a pin that another file holds are not here. "
            "This report moves no pin.",
            part,
        )

    def test_a_run_with_no_move_says_none_and_writes_an_empty_list(self):
        self.repo.commit(
            {"images.json": inventory(self.base("debian", f"trixie-slim@{DIGEST_A}", "docker.io/library/debian"))},
            at=T0 + 99 * DAY,
        )
        lines, text = self.moves()
        data = json.loads(lines[1].partition("=")[2])
        self.assertEqual((data["moves"], data["not_checked"]), ([], []))
        part = text[text.index("### Pins to move") :]
        self.assertIn("\nNone.\n", part)
        self.assertIn("Not checked (the report did not compare the digest): none.", part)
        self.assertNotIn("| Image | New pin |", part)
        self.assertEqual(self.mirror_reads(), [])

    def test_the_part_on_the_moves_goes_to_the_job_summary_as_it_goes_to_the_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary, output = Path(tmp) / "summary.md", Path(tmp) / "output.txt"
            code, text = self.run_report("--moves-output", str(output), env={report.SUMMARY_ENV: str(summary)})
            written = summary.read_text(encoding="utf-8")
        # A part that only the output of the step has does not reach the person who reads the summary.
        self.assertEqual((code, written), (0, text))
        self.assertIn("### Pins to move", written)
        self.assertIn("| `golang` |", written[written.index("### Pins to move") :])

    def test_a_platform_pin_whose_platform_reads_fail_is_a_move_as_it_is_a_new_digest_in_the_report(self):
        # The report keeps the new digest of such a pin when it cannot read the platforms; the moves say the same.
        self.registry = FakeRegistry(
            digests={("docker.io/library/platform", "3-slim"): DIGEST_B},
            platforms={("docker.io/library/platform", ":3-slim"): RuntimeError("TOOMANYREQUESTS")},
        )
        self.repo.commit(
            {"images.json": inventory(self.base("platform", f"3-slim@{DIGEST_A}", "docker.io/library/platform"))},
            at=T0 + 99 * DAY,
        )
        lines, text = self.moves()
        data = json.loads(lines[1].partition("=")[2])
        self.assertEqual(data["not_checked"], [])
        self.assertEqual(
            [(m["name"], m["new"], m["mirror"]) for m in data["moves"]],
            [("platform", f"3-slim@{DIGEST_B}", "not-served")],
        )
        self.assertIn("| `platform` | `3-slim` |", text)
        self.assertIn("**new digest**", text)

    def test_the_mirror_of_the_report_is_the_mirror_of_the_presubmit_image_build(self):
        # A build that takes its bases from another mirror makes the word of this report a word on the wrong mirror.
        build = yaml.safe_load((REPO_ROOT / "deploy" / "docker" / "cloudbuild-ci.yaml").read_text(encoding="utf-8"))
        self.assertEqual(report.BUILD_MIRROR, build["substitutions"]["_DOCKER_HUB_MIRROR"] + "/")

    def test_the_moves_and_the_tracking_data_go_to_one_file_as_two_lines(self):
        # The same file can take both: each option appends its own line.
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.txt"
            code, _ = self.run_report("--tracking-output", str(output), "--moves-output", str(output))
            names = [line.partition("=")[0] for line in output.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((code, names), (0, [report.TRACKING_OUTPUT, report.MOVES_OUTPUT]))

    def test_a_pin_can_move_only_when_each_rule_holds(self):
        pin = {
            "name": "golang",
            "origin": "build-time",
            "repository": self.GOLANG,
            "tag": "1.27.5-alpine",
            "digest": DIGEST_A,
            "source": report.INVENTORY,
            "line": 4,
            "line_held": False,
        }
        self.assertTrue(report.can_move(pin))
        for change in (
            {"origin": "third-party"},
            {"source": "tags.env"},
            {"digest": ""},
            {"tag": "v1.39.6"},
            {"line_held": True},
        ):
            self.assertFalse(report.can_move(pin | change), change)
        # A tag with a suffix, a line and a name are no release tags: each can move.
        for tag in ("1.27.5-alpine", "3.14-slim", "nonroot", "trixie-slim"):
            self.assertTrue(report.can_move(pin | {"tag": tag}), tag)

    def test_the_mirror_reference_is_the_path_behind_docker_hub_at_the_digest(self):
        self.assertEqual(
            report.mirror_reference("docker.io/library/golang", DIGEST_B), f"mirror.gcr.io/library/golang@{DIGEST_B}"
        )
        self.assertEqual(
            report.mirror_reference("docker.io/envoyproxy/envoy", DIGEST_B),
            f"mirror.gcr.io/envoyproxy/envoy@{DIGEST_B}",
        )
        # Another registry, also one whose name only holds the text.
        for repository in ("gcr.io/distroless/static", "quay.io/docker.io/library/x", "mydocker.io/library/x"):
            self.assertIsNone(report.mirror_reference(repository, DIGEST_B), repository)

    def test_a_mirror_read_that_fails_for_any_cause_is_not_served_and_does_not_end_the_run(self):
        for fault in (RuntimeError("MANIFEST_UNKNOWN"), subprocess.TimeoutExpired(["crane"], 300), FileNotFoundError("crane")):
            registry = FakeRegistry(mirror={f"mirror.gcr.io/library/golang@{DIGEST_B}": fault})
            self.assertEqual(report.mirror_state(self.GOLANG, DIGEST_B, registry), "not-served", fault)
        self.assertEqual(report.mirror_state(self.DISTROLESS, DIGEST_B, FakeRegistry()), "none")


class CraneTest(unittest.TestCase):
    """The `crane` wrapper against a command runner that records each call and answers from a list."""

    def runner(self, answers):
        self.calls = []

        def run(argv, **kwargs):
            self.calls.append((argv, kwargs))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        return run

    def crane(self, answers):
        return report.Crane(self.runner(answers))

    @staticmethod
    def done(stdout="", returncode=0, stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)

    def test_the_tag_list_is_one_crane_ls_with_no_shell_and_a_time_limit(self):
        crane = self.crane([self.done("1.0.0\n1.0.1\nlatest\n")])
        self.assertEqual(crane.tags("docker.io/library/nats"), ["1.0.0", "1.0.1", "latest"])
        argv, kwargs = self.calls[0]
        # `--` ends the options, so a name that starts with `-` stays a name.
        self.assertEqual(argv, ["crane", "ls", "--", "docker.io/library/nats"])
        self.assertFalse(kwargs.get("shell", False))
        # The output comes back as text: the tags are compared as text.
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["timeout"], report.CRANE_TIMEOUT_SECONDS)
        self.assertEqual(len(self.calls), 1)

    def test_a_repository_with_no_tag_gives_an_empty_list(self):
        crane = self.crane([self.done("")])
        self.assertEqual(crane.tags("quay.io/o/i"), [])

    def test_the_digest_is_one_crane_digest_of_the_tag(self):
        crane = self.crane([self.done(DIGEST_A + "\n")])
        self.assertEqual(crane.digest("quay.io/o/i", "v1"), DIGEST_A)
        self.assertEqual(self.calls[0][0], ["crane", "digest", "--", "quay.io/o/i:v1"])

    def test_a_command_that_fails_raises_with_its_exit_code_and_the_end_of_its_error_text(self):
        long_text = "x" * 500 + " GET https://quay.io/v2/: unexpected status code 503\n"
        crane = self.crane([self.done(returncode=1, stderr=long_text)])
        with self.assertRaises(RuntimeError) as raised:
            crane.tags("quay.io/o/i")
        text = str(raised.exception)
        self.assertTrue(text.startswith("`crane ls -- quay.io/o/i` failed with exit code 1: "))
        self.assertTrue(text.endswith("unexpected status code 503"))
        self.assertLess(len(text), 400)

    def test_a_tag_that_the_registry_does_not_have_is_a_fault_and_not_a_new_digest(self):
        # What `crane digest` prints for an absent tag: two lines on stderr, exit code 1.
        absent = (
            "HEAD request failed, falling back on GET: HEAD https://quay.io/v2/o/i/manifests/v9: "
            "unexpected status code 404 Not Found (HEAD responses have no body, use GET for details)\n"
            "Error: GET https://quay.io/v2/o/i/manifests/v9: MANIFEST_UNKNOWN: manifest unknown; unknown tag=v9\n"
        )
        crane = self.crane([self.done(returncode=1, stderr=absent)])
        with self.assertRaisesRegex(RuntimeError, r"exit code 1: .*MANIFEST_UNKNOWN: manifest unknown; unknown tag=v9$"):
            crane.digest("quay.io/o/i", "v9")
        # Through the report: the pin is "not checked" with that reason, and it is not due for it.
        pin = {"name": "p", "repository": "quay.io/o/i", "tag": "v9", "digest": DIGEST_A}
        answers = [self.done("v9\n"), self.done(returncode=1, stderr=absent)]
        row = report.assess(pin, 100, self.crane(answers), report.MAX_AGE_DAYS)
        self.assertIsNone(row["digest_moved"])
        self.assertEqual(len(row["not_checked"]), 1)
        self.assertIn("digest: RuntimeError", row["not_checked"][0])
        self.assertIn("unknown tag=v9", row["not_checked"][0])

    def test_the_entries_are_one_crane_manifest_of_the_tag_or_of_the_digest(self):
        index = json.dumps({"manifests": [{"digest": DIGEST_A, "platform": {}}, {"digest": DIGEST_B}]})
        crane = self.crane([self.done(index), self.done(index)])
        self.assertEqual(crane.entry_digests("quay.io/o/i", ":v1"), [DIGEST_A, DIGEST_B])
        self.assertEqual(crane.entry_digests("quay.io/o/i", f"@{DIGEST_C}"), [DIGEST_A, DIGEST_B])
        self.assertEqual(self.calls[0][0], ["crane", "manifest", "--", "quay.io/o/i:v1"])
        self.assertEqual(self.calls[1][0], ["crane", "manifest", "--", f"quay.io/o/i@{DIGEST_C}"])
        # The manifest of one image has no list of entries.
        for single in ('{"config": {}, "layers": []}', '{"manifests": null}'):
            self.assertEqual(self.crane([self.done(single)]).entry_digests("quay.io/o/i", ":v1"), [], single)

    def test_through_the_wrapper_a_pin_of_one_image_in_the_index_of_its_tag_is_not_checked(self):
        pin = {"name": "p", "origin": "build-time", "repository": "quay.io/o/i", "tag": "stable", "digest": DIGEST_A}
        index = self.done(json.dumps({"manifests": [{"digest": DIGEST_C}, {"digest": DIGEST_A}]}))
        answers = [self.done(DIGEST_B + "\n"), index, self.done('{"config": {}, "layers": []}')]
        row = report.assess(pin, 0, self.crane(answers), report.MAX_AGE_DAYS)
        self.assertIsNone(row["digest_moved"])
        self.assertEqual(row["not_checked"], [report.PLATFORM_PIN_FAULT])
        self.assertEqual(
            [call[0][1:] for call in self.calls],
            [["digest", "--", "quay.io/o/i:stable"], ["manifest", "--", "quay.io/o/i:stable"], ["manifest", "--", f"quay.io/o/i@{DIGEST_A}"]],
        )

    def test_a_platform_read_that_fails_through_the_wrapper_keeps_the_new_digest(self):
        pin = {"name": "p", "origin": "build-time", "repository": "quay.io/o/i", "tag": "stable", "digest": DIGEST_A}
        for manifest in (self.done(returncode=1, stderr="busy"), self.done("no JSON"), self.done('{"manifests": [{}]}')):
            row = report.assess(pin, 0, self.crane([self.done(DIGEST_B + "\n"), manifest]), report.MAX_AGE_DAYS)
            self.assertIs(row["digest_moved"], True, manifest.stdout)
            self.assertEqual(row["not_checked"], [], manifest.stdout)

    def test_an_answer_that_is_no_digest_is_a_fault_and_not_a_new_digest(self):
        # Empty, a line beside the digest, and a digest that is too short.
        for answer in ("\n", f"warning: x\n{DIGEST_A}\n", "sha256:abc\n"):
            crane = self.crane([self.done(answer)])
            with self.assertRaisesRegex(ValueError, "gave no digest", msg=repr(answer)):
                crane.digest("quay.io/o/i", "v1")

    def test_a_time_limit_and_a_missing_crane_go_to_the_caller(self):
        # `assess` turns each into a "not checked" row; the wrapper hides neither.
        expired = subprocess.TimeoutExpired(["crane", "ls", "quay.io/o/i"], report.CRANE_TIMEOUT_SECONDS)
        missing = FileNotFoundError(2, "No such file or directory", "crane")
        crane = self.crane([expired, missing])
        with self.assertRaises(subprocess.TimeoutExpired):
            crane.tags("quay.io/o/i")
        with self.assertRaises(FileNotFoundError):
            crane.digest("quay.io/o/i", "v1")


    def test_the_manifest_read_is_one_crane_manifest_of_the_reference_and_a_failure_raises(self):
        served, absent = (f"mirror.gcr.io/library/golang@{digest}" for digest in (DIGEST_A, DIGEST_B))
        crane = self.crane([self.done("{}"), self.done(returncode=1, stderr="MANIFEST_UNKNOWN: manifest unknown")])
        self.assertIsNone(crane.read_manifest(served))
        argv, kwargs = self.calls[0]
        self.assertEqual(argv, ["crane", "manifest", "--", served])
        self.assertEqual(kwargs["timeout"], report.CRANE_TIMEOUT_SECONDS)
        with self.assertRaises(RuntimeError):
            crane.read_manifest(absent)
        self.assertEqual(len(self.calls), 2)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))

    def test_the_workflow_starts_on_a_schedule_and_by_hand_only(self):
        # PyYAML reads the key `on` as the boolean True.
        triggers = self.workflow.get("on") or self.workflow[True]
        self.assertEqual(set(triggers), {"schedule", "workflow_dispatch"})

    def test_the_report_job_can_only_read(self):
        # The report changes no pin and opens no pull request: its job has no
        # permission that writes, and it names no secret. The jobs of the
        # tracking issue are in test_image_pin_tracking.py.
        self.assertEqual(self.workflow["permissions"], {})
        job = self.workflow["jobs"]["report"]
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertNotIn("secrets.", json.dumps(job))

    def test_the_checkout_has_the_history_that_the_age_needs(self):
        steps = self.workflow["jobs"]["report"]["steps"]
        checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertTrue(any("scripts/image_pin_report.py" in s.get("run", "") for s in steps))

    def test_crane_comes_in_by_version_and_checksum_before_the_report_runs(self):
        # A tool with no pin would change what the weekly run does with no commit.
        steps = [s for job in self.workflow["jobs"].values() for s in job["steps"]]
        names = [s.get("name") for s in steps]
        install = next(s for s in steps if s.get("name") == "Install crane")
        self.assertRegex(install["env"]["CRANE_VERSION"], r"^v\d+\.\d+\.\d+$")
        self.assertRegex(install["env"]["CRANE_SHA256"], r"^[0-9a-f]{64}$")
        # The download and the check use the two pins.
        self.assertIn("releases/download/${CRANE_VERSION}/", install["run"])
        self.assertIn('echo "${CRANE_SHA256}  ', install["run"])
        self.assertIn("| sha256sum -c -", install["run"])
        self.assertLess(names.index("Install crane"), names.index("Write the report to the job summary"))
        # An install that fails makes the run red: a green run with no read would tell nobody.
        self.assertNotIn("|| true", install["run"])
        self.assertNotIn("continue-on-error", install)
        self.assertNotIn("if", install)
        for job in self.workflow["jobs"].values():
            self.assertNotIn("continue-on-error", job)


@unittest.skipUnless(all(shutil.which(tool) for tool in STEP_TOOLS), "the install step needs bash, tar and sha256sum")
class InstallStepTest(unittest.TestCase):
    """The run text of the step "Install crane" against stand-in tools: no download and no root.

    A stand-in `curl` gives an archive that the test made, with a `crane` that prints a
    version. A stand-in `sudo` records its command and does the `install` into a folder of
    the test. What only a run on a runner shows stays out: the real download, the real
    archive, and `sudo` on the runner.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.runner_temp = self.tmp / "runner-temp"
        self.runner_temp.mkdir()
        workflow = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
        steps = [s for job in workflow["jobs"].values() for s in job["steps"]]
        self.step = next(s for s in steps if s.get("name") == "Install crane")

        # The archive of the test: one member `crane`, a script that prints a version.
        member = self.tmp / "crane"
        member.write_text("#!/bin/sh\necho 0.0.0-of-the-test\n", encoding="utf-8")
        member.chmod(0o755)
        self.archive = self.tmp / "archive.tar.gz"
        with tarfile.open(self.archive, "w:gz") as tar:
            tar.add(member, arcname="crane")
        self.archive_sha256 = hashlib.sha256(self.archive.read_bytes()).hexdigest()

        self.sudo_calls = self.tmp / "sudo-calls.txt"
        self._tool("curl", CURL_STAND_IN.format(archive=self.archive))
        self._tool("sudo", SUDO_STAND_IN.format(calls=self.sudo_calls, bin=self.bin))

    def _tool(self, name, text):
        path = self.bin / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def run_step(self, sha256):
        env = dict(os.environ)
        env.update(self.step["env"])
        env.update(CRANE_SHA256=sha256, RUNNER_TEMP=str(self.runner_temp), PATH=f"{self.bin}{os.pathsep}{env['PATH']}")
        # The shell line of a `run:` text on a runner: bash stops at the first command that fails.
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", self.step["run"]],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_with_the_right_checksum_the_step_unpacks_installs_and_runs_crane(self):
        result = self.run_step(self.archive_sha256)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.sudo_calls.read_text(encoding="utf-8").split(),
            ["install", "-m", "0755", f"{self.runner_temp}/crane", "/usr/local/bin/crane"],
        )
        # The last line of the step runs the installed command.
        self.assertIn("0.0.0-of-the-test", result.stdout)

    def test_with_a_wrong_checksum_the_step_fails_and_installs_nothing(self):
        # The pin of the workflow is not the sum of the archive of the test.
        result = self.run_step(self.step["env"]["CRANE_SHA256"])
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.sudo_calls.exists())
        self.assertFalse((self.runner_temp / "crane").exists())


class DocsTest(unittest.TestCase):
    def test_the_docs_state_the_cadence_of_the_script(self):
        text = " ".join(CADENCE_DOC.read_text(encoding="utf-8").split())
        self.assertIn(f"The cadence is {report.MAX_AGE_DAYS} days as a first value", text)


if __name__ == "__main__":
    unittest.main()
