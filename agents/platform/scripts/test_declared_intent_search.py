#!/usr/bin/env python3
"""The declared-intent search module (#7950): one source for the harness and the broker."""

from __future__ import annotations

import importlib
import io
import json
import multiprocessing
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "skills" / "fleet-audit" / "scripts"))

import audit_report  # noqa: E402
import declared_intent_search as search  # noqa: E402


class SharedSourceTest(unittest.TestCase):
    def test_the_declarable_table_is_the_audit_tables(self):
        # The broker reads this table, the harness reads AUDITS: they must agree.
        from_audits = {aid: frozenset(spec.declarable) for aid, spec in audit_report.AUDITS.items() if spec.declarable}
        self.assertEqual(from_audits, search.DECLARABLE_BY_AUDIT)
        for aid in audit_report.AUDITS:
            self.assertEqual(audit_report.audit_declarable_checks(aid), search.declarable_checks(aid))
        self.assertEqual(frozenset(), search.declarable_checks("no-such-stream"))

    def test_a_canary_stream_searches_as_its_audit(self):
        # A built-in's canary runs under `<audit>-canary`, the stream its
        # record is named for; it searches as the audit itself does.
        self.assertEqual("compliance-audit", search.stream_audit_id("compliance-audit-canary"))
        self.assertEqual("compliance-audit", search.stream_audit_id("compliance-audit"))
        self.assertEqual("no-such-canary", search.stream_audit_id("no-such-canary"))
        self.assertEqual("x-canary-canary", search.stream_audit_id("x-canary-canary"))
        go = (HERE.parents[2] / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_schedules.go").read_text()
        self.assertIn(f'const builtinCanarySuffix = "{search.CANARY_STREAM_SUFFIX}"', go)

    def test_the_harness_uses_the_modules_own_objects(self):
        # Re-exported, not copied: one definition each.
        for name in ("search_tree", "parse_declarations", "read_intent_paths", "note_paths", "redact_secrets", "ValidationError"):
            with self.subTest(name=name):
                self.assertIs(getattr(audit_report, name), getattr(search, name))
        self.assertTrue(issubclass(audit_report.StartRefused, search.ValidationError))

    def test_the_modules_log_goes_through_the_harness_log(self):
        # Loading audit_report points the sink at its own `log`. Another test
        # can load the file again under a second name, which points the sink
        # at that copy, so this one loads it again first.
        harness = importlib.reload(audit_report)
        with mock.patch.object(harness, "log") as harness_log:
            search.log("a line")
        harness_log.assert_called_once_with("a line")


class SearchTreeTest(unittest.TestCase):
    def test_a_note_under_the_intent_bound_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".kube-agents").mkdir()
            (root / ".kube-agents" / "intent.yaml").write_text("paths:\n  - knowledge/\n", encoding="utf-8")
            (root / "knowledge").mkdir()
            (root / "knowledge" / "checkout.md").write_text(
                "---\ntype: decision\ndeclares:\n  - check: default-sa-automount\n"
                "    namespace: payments\n    object: Deployment/checkout\n---\nWhy it mounts the token.\n",
                encoding="utf-8",
            )
            (root / "elsewhere.md").write_text(
                "---\ntype: decision\ndeclares:\n  - check: netpol-missing\n    namespace: x\n    object: Deployment/y\n---\n",
                encoding="utf-8",
            )
            found, prefixes, unread = search.search_tree(
                root, repo="acme/gitops", declarable=search.declarable_checks("compliance-audit")
            )
        self.assertEqual(["knowledge"], prefixes)
        self.assertEqual([], unread)
        self.assertEqual(1, len(found), found)
        self.assertEqual(
            ("default-sa-automount", "payments", "Deployment/checkout", "acme/gitops", "knowledge/checkout.md"),
            (found[0]["check"], found[0]["namespace"], found[0]["object"], found[0]["repo"], found[0]["path"]),
        )


NOTE = (
    "---\ntype: decision\ndeclares:\n  - check: {check}\n    namespace: payments\n"
    "    object: Deployment/{name}\n---\nWhy {name} is this way.\n"
)


def git(cwd, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True).stdout


def fixture_repo(root: Path, intent: str | None = "paths:\n  - knowledge/\n") -> str:
    """A GitOps repository: notes under the bound and outside it, and a linked note."""
    git(root, "init", "-q", "-b", "main")
    if intent is not None:
        (root / ".kube-agents").mkdir()
        (root / ".kube-agents" / "intent.yaml").write_text(intent, encoding="utf-8")
    (root / "knowledge" / "deep").mkdir(parents=True)
    (root / "knowledge" / "checkout.md").write_text(NOTE.format(check="default-sa-automount", name="checkout"), encoding="utf-8")
    (root / "knowledge" / "deep" / "cart.md").write_text(NOTE.format(check="netpol-missing", name="cart"), encoding="utf-8")
    (root / "knowledge" / "fault.md").write_text(NOTE.format(check="blocking-pdb", name="api"), encoding="utf-8")
    (root / "elsewhere.md").write_text(NOTE.format(check="netpol-missing", name="outside"), encoding="utf-8")
    os.symlink("../elsewhere.md", root / "knowledge" / "linked.md")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "fixture")
    return git(root, "rev-parse", "HEAD").decode().strip()


def tar_of(members) -> bytes:
    """A tar built by hand, for member shapes `git archive` never writes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def member(name, kind=tarfile.REGTYPE, data=b"x", linkname=""):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    return info, (data if kind == tarfile.REGTYPE else None)


class BrokerRecordTest(unittest.TestCase):
    """The broker's record (#7950): the harness's search, on one revision's archive."""

    AUDIT = "compliance-audit"
    REPO = "acme/gitops"
    RUN = "task-0123456789abcdef"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def broker_side(self, repo_dir: Path, revision: str) -> dict:
        tree = self.tmp / "copy"
        tree.mkdir()
        search.extract_archive(git(repo_dir, "archive", "--format=tar", revision), tree)
        return search.broker_record(tree, repo=self.REPO, revision=revision, audit_id=self.AUDIT, run_id=self.RUN)

    def test_the_record_matches_the_harness_on_the_same_commit(self):
        # Parity: `start`'s own search of a checkout of the GitOps repository
        # and the broker's search of that commit's archive agree, entry for entry.
        repo_dir = self.tmp / "gitops"
        repo_dir.mkdir()
        revision = fixture_repo(repo_dir)
        harness = importlib.reload(audit_report)
        harness.set_content_mode(False)
        declarations, searched, sources = harness.discover_declarations(self.AUDIT, self.REPO, repo_dir, [])
        record = self.broker_side(repo_dir, revision)
        self.assertEqual(searched, record["searched"])
        self.assertEqual(declarations, record["declarations"])
        self.assertEqual(sources[0]["paths"], record["paths"])
        self.assertEqual(
            [("default-sa-automount", "knowledge/checkout.md"), ("netpol-missing", "knowledge/deep/cart.md")],
            sorted((d["check"], d["path"]) for d in record["declarations"]),
        )
        self.assertEqual((self.RUN, self.REPO, "broker"), (record["run_id"], record["repo"], record["computed_by"]))

    def test_the_record_matches_with_no_bound_and_with_a_linked_bound(self):
        for intent in (None, "symlink"):
            with self.subTest(intent=intent):
                repo_dir = self.tmp / f"gitops-{intent}"
                repo_dir.mkdir()
                if intent == "symlink":
                    (repo_dir / "real.yaml").write_text("paths:\n  - knowledge/\n", encoding="utf-8")
                    (repo_dir / ".kube-agents").mkdir()
                    os.symlink("../real.yaml", repo_dir / ".kube-agents" / "intent.yaml")
                revision = fixture_repo(repo_dir, intent=None)
                harness = importlib.reload(audit_report)
                harness.set_content_mode(False)
                declarations, searched, _ = harness.discover_declarations(self.AUDIT, self.REPO, repo_dir, [])
                copy = self.tmp / "copy"
                __import__("shutil").rmtree(copy, ignore_errors=True)
                record = self.broker_side(repo_dir, revision)
                self.assertEqual((searched, declarations), (record["searched"], record["declarations"]))
                self.assertIn("outside", json.dumps(record["declarations"]))

    def test_a_link_in_the_copy_points_at_nothing(self):
        repo_dir = self.tmp / "gitops"
        repo_dir.mkdir()
        revision = fixture_repo(repo_dir)
        tree = self.tmp / "copy"
        tree.mkdir()
        search.extract_archive(git(repo_dir, "archive", "--format=tar", revision), tree)
        link = tree / "knowledge" / "linked.md"
        self.assertTrue(link.is_symlink())
        self.assertEqual(search.INERT_LINK_TARGET, os.readlink(link))
        self.assertFalse(link.exists())

    def test_a_stream_with_no_declared_intent_step_searches_nothing(self):
        record = search.broker_record(self.tmp, repo=self.REPO, revision="a" * 40, audit_id="no-such-stream", run_id=self.RUN)
        self.assertEqual(([], []), (record["searched"], record["declarations"]))

    def test_no_commit_id_or_an_unreadable_note_is_not_searched(self):
        repo_dir = self.tmp / "gitops"
        repo_dir.mkdir()
        revision = fixture_repo(repo_dir)
        tree = self.tmp / "copy"
        tree.mkdir()
        search.extract_archive(git(repo_dir, "archive", "--format=tar", revision), tree)
        for bad in ("", "HEAD", "a" * 39):
            with self.subTest(revision=bad):
                record = search.broker_record(tree, repo=self.REPO, revision=bad, audit_id=self.AUDIT, run_id=self.RUN)
                self.assertEqual(([], []), (record["searched"], record["declarations"]))
        (tree / "knowledge" / "checkout.md").write_bytes(b"\xff\xfe not utf-8")
        record = search.broker_record(tree, repo=self.REPO, revision=revision, audit_id=self.AUDIT, run_id=self.RUN)
        self.assertEqual(([], []), (record["searched"], record["declarations"]))

    def test_an_archive_that_would_leave_the_copy_is_refused(self):
        for members in (
            [member("/etc/passwd")],
            [member("../outside.md")],
            [member("knowledge/../../outside.md")],
            [member("knowledge/./note.md")],
            [member("knowledge//note.md")],
            [member("knowledge/", tarfile.DIRTYPE), member("knowledge/hard.md", tarfile.LNKTYPE, linkname="x")],
            [member("dev", tarfile.CHRTYPE)],
            [member("fifo", tarfile.FIFOTYPE)],
            [member("knowledge", tarfile.SYMTYPE, linkname="/etc"), member("knowledge/passwd")],
            [member("knowledge", tarfile.SYMTYPE, linkname="/etc"), member("knowledge/sub", tarfile.DIRTYPE)],
        ):
            with self.subTest(members=[m[0].name for m in members]):
                tree = self.tmp / "copy"
                __import__("shutil").rmtree(tree, ignore_errors=True)
                tree.mkdir()
                with self.assertRaises(search.UnsafeArchive):
                    search.extract_archive(tar_of(members), tree)
                self.assertFalse((self.tmp / "outside.md").exists())

    def test_a_name_written_twice_is_refused(self):
        tree = self.tmp / "copy"
        tree.mkdir()
        with self.assertRaises(FileExistsError):
            search.extract_archive(tar_of([member("a.md"), member("a.md")]), tree)


def finishes_within(seconds, call, *args):
    """Whether `call(*args)` returns within `seconds`, run in a child process killed at the deadline.

    A child rather than a thread: one slow regex call holds the GIL, so a
    thread's deadline can't fire until the call returns. A quadratic
    regression then fails the test by name instead of running until the job's
    own timeout. Where `fork` isn't available the call runs inline, unbounded.
    """
    try:
        context = multiprocessing.get_context("fork")
    except ValueError:
        call(*args)
        return True
    child = context.Process(target=call, args=args, daemon=True)
    child.start()
    child.join(seconds)
    if child.is_alive():
        child.kill()
        child.join()
        return False
    return child.exitcode == 0


class LinearJwtTokenShapeTest(unittest.TestCase):
    """#8324: the token shapes are redacted in time linear in the text, as `_TOKEN_SHAPE_RE.sub` redacts them."""

    LAYOUTS = (
        "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "eyJ-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "eyJAAAA.eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "eyJ-" * 50 + ".eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        # A shape that starts before a JWT and runs into it, and the other way.
        "ya29.SYNTHETICaaaaaaaaaaaaeyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "ya29.SYNTHETICaaaaaaaaaaaaeyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q then eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
        "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwsk-SYNTHETICxNOTxAxKEYxABCDEFGHIJKLM",
        "see xoxb-SYNTHETIC-NOT-A-TOKEN then eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q and hf_SYNTHETICnotatokenABCD",
        "nothing to redact here",
        ("hf_" + "a" * 17 + "eyJ-") * 3 + "." + "b" * 10 + "." + "c" * 10,
        "eyJaaaaaaaaaa.aaaaaaaaaa.aaaaaaaya29." * 3,
        "eyJ-hf_" + "a" * 20 + " eyJ-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2Q",
    )
    # Near the credential broker's 4 MiB output cap.
    RUNS = (
        "eyJ-" * (1024 * 1024),
        "eyJAAAAAAAAAA." * (300 * 1024),
        "sk-eyJ-" * (600 * 1024),
        # Another shape's match that takes a JWT's prefix, over and over; and
        # a JWT that ends where `ya29.`, whose alphabet holds `.`, starts.
        ("hf_" + "a" * 17 + "eyJ-") * (160 * 1024) + "." + "b" * 10 + "." + "c" * 10,
        "eyJaaaaaaaaaa.aaaaaaaaaa.aaaaaaaya29." * (110 * 1024),
        "xoxb-aaaaaaaaaaeyJ_" * (220 * 1024),
    )

    def test_redacts_what_the_alternation_redacts(self):
        for text in self.LAYOUTS:
            with self.subTest(text=text[:40]):
                self.assertEqual(
                    search._TOKEN_SHAPE_RE.sub(search.REDACTED, text),
                    search._redact_token_shapes(text),
                )

    def test_many_jwt_starts_are_read_in_linear_time(self):
        for text in self.RUNS:
            with self.subTest(text=text[:16]):
                # Well under a second on a laptop; the alternation's `sub` ran for minutes.
                self.assertTrue(finishes_within(4.0, search._redact_token_shapes, text), "not linear")


def redacts_nothing(text):
    """Raise unless `redact_secrets` returns `text` unchanged: a run that matches can end early."""
    if search.redact_secrets(text) != text:
        raise AssertionError("the run holds a match")


class LinearRedactSecretsTest(unittest.TestCase):
    """#8462: `redact_secrets` as a whole, URL credential pattern included, runs in time linear in the text."""

    # The pattern before #8462, which started at the scheme.
    SCHEME_ANCHORED = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^\s:/@]+:)[^\s@/]+(@)")

    URLS = (
        "--model-url=https://user:hunter2@models.example.com/v1",
        "postgresql://app:pw@db:5432/x and redis://:pw@cache",
        "git+ssh://deploy:tok@git.example.com/repo.git",
        "two: http://a:b@h1/ https://c:d@h2/",
        "https://example.com/no/credential",
        "mailto:someone@example.com",
        "user:pass@host with no scheme",
    )
    # Where each character class stops, as (text, redacted). A class that
    # admits one more character fails its row.
    BOUNDARIES = (
        # The user stops at the first `:`, so the rest is the password.
        ("https://a:b:c@h/x", f"https://a:{search.REDACTED}@h/x"),
        # Neither half crosses whitespace.
        ("https://host:8080\nsee me@x", "https://host:8080\nsee me@x"),
        ("https://u\nx:p@h", "https://u\nx:p@h"),
        # The password stops at the first `@`; the user holds none.
        ("postgres://u:p@db?x=a@b", f"postgres://u:{search.REDACTED}@db?x=a@b"),
        ("https://u@h:p@x", "https://u@h:p@x"),
        # The user stops at the first `/`: a colon in the path is no credential.
        ("https://h/p:x@y", "https://h/p:x@y"),
        # `//` without the colon is no scheme separator.
        ("a//u:p@h", "a//u:p@h"),
    )
    # 256 KiB each: under 0.1 s here, where the scheme-anchored pattern runs for
    # over a minute on the first two. None of them holds a match, so none can
    # end early.
    RUN_CHARS = 256 * 1024
    RUNS = (
        # A scheme could start at every word boundary: the run the scheme-anchored pattern read again from each.
        "eyJ-" * (RUN_CHARS // 4),
        "a-" * (RUN_CHARS // 2),
        "eyJAAAAAAAAAA." + "eyJ-" * (RUN_CHARS // 4),
        "a://" * (RUN_CHARS // 4),
        "://a:" + "b" * RUN_CHARS,
        "x://a:b" * (RUN_CHARS // 7),
    )

    def test_redacts_what_the_scheme_anchored_pattern_redacts(self):
        for text in self.URLS:
            with self.subTest(text=text):
                self.assertEqual(
                    self.SCHEME_ANCHORED.sub(rf"\1{search.REDACTED}\2", text),
                    search._URL_CREDENTIAL_RE.sub(rf"\1{search.REDACTED}\2", text),
                )

    def test_each_character_class_stops_where_the_credential_does(self):
        for text, redacted in self.BOUNDARIES:
            with self.subTest(text=text):
                self.assertEqual(redacted, search.redact_secrets(text))

    def test_redacts_a_credential_after_a_missing_or_malformed_scheme(self):
        for text in ("://u:hunter2@h", "1a://u:hunter2@h", "_https://u:hunter2@h"):
            with self.subTest(text=text):
                self.assertNotIn("hunter2", search.redact_secrets(text))

    def test_many_starts_are_read_in_linear_time(self):
        for text in self.RUNS:
            with self.subTest(text=text[:16]):
                # In the child, so a quadratic pattern fails at the deadline.
                self.assertTrue(finishes_within(4.0, redacts_nothing, text), "not linear, or a run that matches")


if __name__ == "__main__":
    unittest.main()
