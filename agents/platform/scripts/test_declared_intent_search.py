#!/usr/bin/env python3
"""The declared-intent search module (#7950): one source for the harness and the broker."""

from __future__ import annotations

import importlib
import multiprocessing
import re
import sys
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
