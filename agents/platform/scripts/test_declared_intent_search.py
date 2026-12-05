#!/usr/bin/env python3
"""The declared-intent search module (#7950): one source for the harness and the broker."""

from __future__ import annotations

import importlib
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


if __name__ == "__main__":
    unittest.main()
